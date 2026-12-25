#! verify_cmd: python3 -B -m unittest tests/cli/test_kova_update_toolchain.py && git diff --check
"""Offline and mock-server coverage for ``kova update``."""

import hashlib
import json
import os
from pathlib import Path
import shutil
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


def run_update(
    project: Path,
    cache: Path,
    *extra: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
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
    return subprocess.run(command, text=True, capture_output=True, check=False, env=env)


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

    @unittest.skipUnless(shutil.which("unzip"), "requires unzip tool")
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
            selected = run_update(project, root / "cache", "--version", "v0.5.2", "--offline")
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

    @unittest.skipIf(os.name == "nt", "Windows paths disallow quotes and newlines")
    def test_json_output_escapes_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            escaped_target = 'target"line\n'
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


    def test_github_release_nested_uploader_and_body_assets_and_temp_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            isolated_tmp = root / "tmp"
            isolated_tmp.mkdir()

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path == "/release.json":
                        body = json.dumps(
                            {
                                "tag_name": "nightly",
                                "body": 'Release notes mentioning assets [{"name": "fake"}] before real array',
                                "assets": [
                                    {
                                        "name": "kova-darwin-arm64.tar.gz",
                                        "label": None,
                                        "uploader": {"login": "github-actions[bot]", "id": 41898282},
                                        "digest": "sha256:" + "0" * 64,
                                        "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/wrong.tar.gz",
                                    },
                                    {
                                        "name": "kova-test-target.tar.gz",
                                        "label": None,
                                        "uploader": {"login": "github-actions[bot]", "id": 41898282},
                                        "digest": f"sha256:{digest.upper()}",
                                        "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/toolchain.tar.gz",
                                    },
                                ],
                            },
                            indent=2,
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

                def log_message(self, format, *args):  # noqa: A002
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            env = dict(
                os.environ,
                TMPDIR=str(isolated_tmp),
                TEMP=str(isolated_tmp),
                TMP=str(isolated_tmp),
            )
            try:
                result = run_update(
                    project,
                    root / "cache",
                    "--metadata-url",
                    f"http://127.0.0.1:{server.server_port}/release.json",
                    env=env,
                )
            finally:
                server.shutdown()
                thread.join()
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["version"], "nightly")
            self.assertEqual(payload["sha256"], digest)
            self.assertTrue((root / "cache" / "nightly" / "test-target" / "toolchain" / "bin" / "kova").is_file())
            self.assertEqual(list(isolated_tmp.glob("kova-update-*")), [])

    def test_nightly_channel_requests_tags_nightly_endpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            requested_paths: list[str] = []

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    requested_paths.append(self.path)
                    if self.path == "/repos/kova-pl/kova/releases/tags/nightly":
                        body = json.dumps(
                            {
                                "tag_name": "nightly",
                                "assets": [
                                    {
                                        "name": "kova-test-target.tar.gz",
                                        "uploader": {"login": "github-actions[bot]"},
                                        "digest": f"sha256:{digest}",
                                        "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/nightly.tar.gz",
                                    }
                                ],
                            }
                        ).encode()
                    elif self.path == "/nightly.tar.gz":
                        body = archive.read_bytes()
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):  # noqa: A002
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = run_update(
                    project,
                    root / "cache",
                    "--channel",
                    "nightly",
                    "--base-url",
                    f"http://127.0.0.1:{server.server_port}",
                )
            finally:
                server.shutdown()
                thread.join()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(requested_paths[0], "/repos/kova-pl/kova/releases/tags/nightly")

    def test_ghcr_manifest_nested_annotations_extracts_layer_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path == "/v2/kova-pl/kova/manifests/v0.5.0":
                        body = json.dumps(
                            {
                                "schemaVersion": 2,
                                "layers": [
                                    {
                                        "annotations": {"org.opencontainers.image.title": "kova-test-target.tar.gz"},
                                        "digest": f"sha256:{digest}",
                                    }
                                ],
                            },
                            indent=2,
                        ).encode()
                    elif self.path == f"/v2/kova-pl/kova/blobs/sha256:{digest}":
                        body = archive.read_bytes()
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):  # noqa: A002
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
            self.assertEqual(json.loads(result.stdout)["sha256"], digest)

    def test_uppercase_sha256_accepted_and_normalized_without_deleting_offline_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            result = run_update(
                project,
                root / "cache",
                "--offline",
                "--archive",
                str(archive),
                "--sha256",
                digest.upper(),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["sha256"], digest)
            self.assertTrue(archive.is_file())

    def test_download_staging_dir_cleaned_on_sha256_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, _digest = make_archive(root)
            isolated_tmp = root / "tmp"
            isolated_tmp.mkdir()

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):  # noqa: N802
                    if self.path == "/release.json":
                        body = json.dumps(
                            {
                                "tag_name": "v0.5.9",
                                "assets": [
                                    {
                                        "name": "kova-test-target.tar.gz",
                                        "digest": "sha256:" + "0" * 64,
                                        "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/toolchain.tar.gz",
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

                def log_message(self, format, *args):  # noqa: A002
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            env = dict(
                os.environ,
                TMPDIR=str(isolated_tmp),
                TEMP=str(isolated_tmp),
                TMP=str(isolated_tmp),
            )
            try:
                result = run_update(
                    project,
                    root / "cache",
                    "--metadata-url",
                    f"http://127.0.0.1:{server.server_port}/release.json",
                    env=env,
                )
            finally:
                server.shutdown()
                thread.join()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SHA-256 mismatch", result.stderr)
            self.assertEqual(list(isolated_tmp.glob("kova-update-*")), [])

    def test_nested_missing_cache_dir_created_recursively(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            (project / "mod.kova").write_text('Mod {name: "app", version: "0.1.0"}\n', encoding="utf-8")
            archive, digest = make_archive(root)
            nested_cache = root / "nested" / "deep" / "cache"
            result = run_update(
                project,
                nested_cache,
                "--offline",
                "--archive",
                str(archive),
                "--sha256",
                digest,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((nested_cache / "v0.5.0" / "test-target" / "toolchain" / "bin" / "kova").is_file())

if __name__ == "__main__":
    unittest.main()
