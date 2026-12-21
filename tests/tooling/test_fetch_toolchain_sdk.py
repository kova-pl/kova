"""Offline unit tests for the pinned toolchain SDK fetcher [KOV-1237]."""

from contextlib import redirect_stderr
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import urllib.response


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "fetch_toolchain_sdk.py"
LOCKFILE = ROOT / "toolchain-sdk.lock.json"
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_toolchain_sdk as fetcher


def write_sdk_tree(destination: Path, target: str, tag: str, record: dict) -> None:
    destination.mkdir(parents=True)
    (destination / "bin").mkdir()
    (destination / "sdk-metadata.json").write_text(
        json.dumps({"tag": tag, "target": target, "schema_version": 2}),
        encoding="utf-8",
    )
    for artifact in record["required_artifacts"]:
        path = destination / artifact
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    headers = destination / "include" / "openssl"
    (headers / "base.h").write_text("#define OPENSSL_IS_AWSLC\n", encoding="utf-8")
    (headers / "opensslconf.h").write_text("/* compatibility flags */\n", encoding="utf-8")
    (headers / "target.h").write_text("#define OPENSSL_THREADS\n", encoding="utf-8")


def build_sdk_archive(directory: Path, target: str, *, nested: bool = True) -> tuple[Path, dict]:
    lock = json.loads(LOCKFILE.read_text(encoding="utf-8"))
    record = dict(lock["targets"][target])
    staging = directory / "sdk"
    write_sdk_tree(staging, target, lock["tag"], record)
    payload = directory / "fixture.tar"
    with tarfile.open(payload, "w") as archive:
        archive.add(staging, arcname="package-root" if nested else ".")
    archive = directory / "fixture.tar.zst"
    with archive.open("wb") as stream:
        subprocess.run(
            ["zstd", "-q", "-c", str(payload)],
            stdout=stream,
            check=True,
        )
    record["url"] = archive.resolve().as_uri()
    record["sha256"] = fetcher.sha256_file(archive)
    record["bytes"] = archive.stat().st_size
    record["archive"] = archive.name
    return archive, record


class LockfileTests(unittest.TestCase):
    def test_lockfile_is_valid_for_all_immutable_targets(self):
        lock = fetcher.load_lockfile(LOCKFILE)
        self.assertEqual(lock["schema_version"], 1)
        self.assertEqual(lock["repo"], "kova-pl/kova-toolchain")
        self.assertEqual(lock["tag"], "llvm-23.1.6-sdk-v2")
        self.assertEqual(lock["llvm_version"], "23.1.6")
        self.assertEqual(
            set(lock["targets"]),
            {"linux-x86_64", "linux-aarch64", "macos-arm64", "windows-x86_64"},
        )
        for target, record in lock["targets"].items():
            with self.subTest(target=target):
                self.assertRegex(record["sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(
                    record["url"],
                    "https://github.com/kova-pl/kova-toolchain/releases/download/"
                    f"{lock['tag']}/{record['archive']}",
                )
                self.assertGreater(record["bytes"], 0)
                for artifact in fetcher.AWS_LC_ARTIFACTS:
                    self.assertIn(artifact, record["required_artifacts"])

    def test_records_use_manifest_sizes(self):
        lock = fetcher.load_lockfile(LOCKFILE)
        self.assertEqual(
            {target: record["bytes"] for target, record in lock["targets"].items()},
            {
                "linux-x86_64": 63058102,
                "linux-aarch64": 60570928,
                "macos-arm64": 51973869,
                "windows-x86_64": 1055682034,
            },
        )

    def test_host_tools_lock_pins_the_three_posix_targets(self):
        lock = fetcher.load_lockfile(fetcher.HOST_TOOLS_LOCKFILE, host_tools=True)
        self.assertEqual(lock["tag"], "llvm-23.1.6-host-tools-v1")
        self.assertEqual(
            {target: (record["llvm_version"], record["bytes"]) for target, record in lock["targets"].items()},
            {
                "linux-x86_64": ("23.1.6", 162532735),
                "linux-aarch64": ("23.1.6", 174764511),
                "macos-arm64": ("23.1.5", 111822862),
            },
        )


class TargetAliasTests(unittest.TestCase):
    def test_target_aliases_normalize_to_release_names(self):
        expected = {
            "linux-x64": "linux-x86_64",
            "linux-x86_64": "linux-x86_64",
            "linux-arm64": "linux-aarch64",
            "linux-aarch64": "linux-aarch64",
            "macos-arm64": "macos-arm64",
            "windows-x64": "windows-x86_64",
            "windows-x86_64": "windows-x86_64",
        }
        for alias, target in expected.items():
            with self.subTest(alias=alias):
                self.assertEqual(fetcher.normalize_target(alias), target)


class CliTests(unittest.TestCase):
    def test_print_plan_resolves_alias_without_network(self):
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--target", "linux-x64", "--print-plan"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        plan = json.loads(completed.stdout)
        self.assertEqual(plan["target"], "linux-x86_64")
        self.assertEqual(plan["tag"], "llvm-23.1.6-sdk-v2")
        self.assertEqual(plan["bytes"], 63058102)

    def test_verify_only_cli_accepts_full_layout_and_rejects_missing_artifact(self):
        lock = fetcher.load_lockfile(LOCKFILE)
        record = lock["targets"]["linux-x86_64"]
        with tempfile.TemporaryDirectory() as temporary:
            dest = Path(temporary) / "sdk"
            write_sdk_tree(dest, "linux-x86_64", lock["tag"], record)
            (dest / fetcher.MARKER).write_text(record["sha256"] + "\n", encoding="utf-8")
            command = [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--target",
                "linux-x64",
                "--dest",
                str(dest),
                "--verify-only",
            ]
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            (dest / record["required_artifacts"][0]).unlink()
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertNotEqual(completed.returncode, 0)
            self.assertRegex(completed.stderr, "missing")


class SdkValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dest = Path(temporary.name)
        self.target = "linux-x86_64"
        self.lock = {"tag": "fixture-sdk"}
        self.record = {"sha256": "a" * 64, "required_artifacts": ["lib/libssl.a"]}
        (self.dest / fetcher.MARKER).write_text(self.record["sha256"], encoding="utf-8")
        (self.dest / "sdk-metadata.json").write_text(
            json.dumps({"tag": self.lock["tag"], "target": self.target, "schema_version": 2}),
            encoding="utf-8",
        )
        for artifact in (*self.record["required_artifacts"], *fetcher.AWS_LC_ARTIFACTS):
            self.write_sdk_file(artifact, "fixture\n")
        self.write_sdk_file("include/openssl/base.h", "#define OPENSSL_IS_AWSLC\n")
        self.write_sdk_file("include/openssl/opensslconf.h", "/* compatibility flags */\n")
        self.write_sdk_file("include/openssl/target.h", "# define OPENSSL_THREADS\n")

    def write_sdk_file(self, path, contents):
        artifact = self.dest / path
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(contents, encoding="utf-8")

    def validate(self):
        fetcher.validate_sdk(self.dest, self.target, self.lock, self.record)

    def test_aws_lc_enables_threads_in_target_header(self):
        self.validate()

    def test_aws_lc_accepts_thread_define_in_configuration(self):
        (self.dest / "include/openssl/target.h").unlink()
        self.write_sdk_file("include/openssl/opensslconf.h", "#define OPENSSL_THREADS 1\n")
        self.validate()

    def test_aws_lc_requires_thread_support(self):
        self.write_sdk_file("include/openssl/target.h", "// #define OPENSSL_THREADS\n")
        with self.assertRaisesRegex(fetcher.SdkError, "lacks AWS-LC thread support"):
            self.validate()

    def test_aws_lc_rejects_disabled_threads(self):
        self.write_sdk_file(
            "include/openssl/opensslconf.h",
            "#define OPENSSL_NO_THREADS_CORRUPT_MEMORY_AND_LEAK_SECRETS_IF_THREADED\n",
        )
        with self.assertRaisesRegex(fetcher.SdkError, "lacks AWS-LC thread support"):
            self.validate()

    def test_aws_lc_requires_provider_artifacts(self):
        for artifact in fetcher.AWS_LC_ARTIFACTS:
            with self.subTest(artifact=artifact):
                path = self.dest / artifact
                contents = path.read_text(encoding="utf-8")
                path.unlink()
                with self.assertRaisesRegex(fetcher.SdkError, f"missing {artifact}"):
                    self.validate()
                self.write_sdk_file(artifact, contents)

    def test_aws_lc_rejects_wrong_provider_header(self):
        self.write_sdk_file("include/openssl/base.h", "/* different provider */\n")
        with self.assertRaisesRegex(fetcher.SdkError, "lacks OPENSSL_IS_AWSLC"):
            self.validate()

    def test_legacy_linux_sdk_checks_openssl_configuration(self):
        self.write_sdk_file(
            "sdk-metadata.json",
            json.dumps({"tag": self.lock["tag"], "target": self.target, "schema_version": 1}),
        )
        with self.assertRaisesRegex(fetcher.SdkError, "lacks OPENSSL_THREADS"):
            self.validate()
        self.write_sdk_file("include/openssl/configuration.h", "#define OPENSSL_THREADS 1\n")
        self.validate()


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("zstd") is None:
            self.skipTest("zstd CLI required")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.lock = fetcher.load_lockfile(LOCKFILE)

    def test_local_archive_extracts_and_verifies(self):
        archive, record = build_sdk_archive(self.root, "linux-x86_64")
        destination = self.root / "cache"
        lock = dict(self.lock)
        lock["targets"] = dict(self.lock["targets"])
        lock["targets"]["linux-x86_64"] = record
        fetcher.extract_and_verify(
            archive, destination, "linux-x86_64", lock, record, shutil.which("zstd")
        )
        fetcher.validate_sdk(destination, "linux-x86_64", lock, record)
        self.assertEqual(
            (destination / fetcher.MARKER).read_text(encoding="utf-8").strip(),
            record["sha256"],
        )

    def test_archive_without_a_packaged_root_extracts_to_destination(self):
        archive, record = build_sdk_archive(self.root, "macos-arm64", nested=False)
        destination = self.root / "rootless-cache"
        lock = dict(self.lock)
        lock["targets"] = dict(self.lock["targets"])
        lock["targets"]["macos-arm64"] = record
        fetcher.extract_and_verify(
            archive, destination, "macos-arm64", lock, record, shutil.which("zstd")
        )
        self.assertTrue((destination / "sdk-metadata.json").is_file())

    def test_extraction_replaces_read_only_stale_destination(self):
        target = "windows-x86_64"
        archive, record = build_sdk_archive(self.root, target)
        destination = self.root / "stale-cache"
        nested = destination / "old" / "nested"
        nested.mkdir(parents=True)
        stale = nested / "stale.txt"
        stale.write_text("old", encoding="utf-8")
        stale.chmod(stat.S_IREAD)
        nested.chmod(0o500)
        nested.parent.chmod(0o500)
        old_backup = self.root / ".stale-cache.old"
        old_backup.mkdir()

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            fetcher.extract_and_verify(
                archive, destination, target, self.lock, record, shutil.which("zstd")
            )

        fetcher.validate_sdk(destination, target, self.lock, record)
        self.assertFalse(stale.exists())
        self.assertTrue(old_backup.is_dir())
        self.assertEqual(list(self.root.glob(".stale-cache.old-*")), [])
        self.assertEqual(stderr.getvalue(), "")

    def test_locked_backup_does_not_prevent_github_env_export(self):
        target = "windows-x86_64"
        archive, record = build_sdk_archive(self.root, target)
        self.lock["targets"][target] = record
        destination = (self.root / "cache").resolve()
        destination.mkdir()
        (destination / "stale.txt").write_text("old", encoding="utf-8")
        env = self.root / "github-env"
        path = self.root / "github-path"
        stderr = io.StringIO()
        original_cleanup = fetcher._rmtree_force

        def remove_tree(tree):
            if tree.name.startswith(".cache.old-"):
                raise PermissionError("SDK backup is locked")
            original_cleanup(tree)

        with (
            patch.dict(os.environ, {"GITHUB_ENV": str(env), "GITHUB_PATH": str(path)}),
            patch.object(fetcher, "load_lockfile", return_value=self.lock),
            patch.object(
                fetcher, "download_record", side_effect=lambda _, dest: shutil.copyfile(archive, dest)
            ),
            patch.object(fetcher, "_rmtree_force", side_effect=remove_tree),
            redirect_stderr(stderr),
        ):
            result = fetcher.main(
                ["--target", target, "--dest", str(destination), "--github-env"]
            )

        self.assertEqual(result, 0, stderr.getvalue())
        fetcher.validate_sdk(destination, target, self.lock, record)
        backup, = destination.parent.glob(".cache.old-*")
        self.assertTrue((backup / "stale.txt").is_file())
        self.assertIn(f"could not remove backup {backup}", stderr.getvalue())
        self.assertIn("SDK backup is locked", stderr.getvalue())
        env_text = env.read_text(encoding="utf-8")
        self.assertIn(f"LLVM_ROOT={destination.as_posix()}\n", env_text)
        self.assertIn(f"VCPKG_INSTALLED_DIR={destination.as_posix()}/vcpkg-installed\n", env_text)
        self.assertEqual(path.read_text(encoding="utf-8").strip(), (destination / "bin").as_posix())

    def test_failed_install_restores_stale_destination(self):
        target = "windows-x86_64"
        archive, record = build_sdk_archive(self.root, target)
        destination = self.root / "cache"
        destination.mkdir()
        stale = destination / "stale.txt"
        stale.write_text("old", encoding="utf-8")
        replace = Path.replace

        def fail_install(source, target_path):
            if source.name == "package-root":
                raise PermissionError("SDK install path is locked")
            return replace(source, target_path)

        with (
            patch.object(Path, "replace", autospec=True, side_effect=fail_install),
            self.assertRaisesRegex(fetcher.SdkError, "cannot install SDK.*install path is locked"),
        ):
            fetcher.extract_and_verify(
                archive, destination, target, self.lock, record, shutil.which("zstd")
            )

        self.assertEqual(stale.read_text(encoding="utf-8"), "old")
        self.assertEqual(list(self.root.glob(".cache.*")), [])

    def test_verify_only_accepts_verified_cache_and_rejects_corruption(self):
        archive, record = build_sdk_archive(self.root, "windows-x86_64")
        destination = self.root / "cache"
        lock = dict(self.lock)
        lock["targets"] = dict(self.lock["targets"])
        lock["targets"]["windows-x86_64"] = record
        fetcher.extract_and_verify(
            archive, destination, "windows-x86_64", lock, record, shutil.which("zstd")
        )
        command = [
            sys.executable,
            "-B",
            str(SCRIPT),
            "--target",
            "windows-x64",
            "--dest",
            str(destination),
            "--verify-only",
            "--lockfile",
            str(self.root / "lock.json"),
        ]
        lockfile = self.root / "lock.json"
        lockfile.write_text(json.dumps(lock), encoding="utf-8")
        fetcher.validate_sdk(destination, "windows-x86_64", lock, record)
        (destination / record["required_artifacts"][0]).unlink()
        with self.assertRaisesRegex(fetcher.SdkError, "missing"):
            fetcher.validate_sdk(destination, "windows-x86_64", lock, record)


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.dest = self.root / "sdk"
        self.dest.mkdir()
        (self.dest / "bin").mkdir()

    def emit(self, target: str) -> tuple[str, str]:
        env = self.root / f"{target}.env"
        path = self.root / f"{target}.path"
        with patch.dict(os.environ, {"VCPKG_INSTALLATION_ROOT": str(self.root / "vcpkg")}):
            fetcher.emit_github_env(self.dest, target, env, path)
        return env.read_text(encoding="utf-8"), path.read_text(encoding="utf-8") if path.exists() else ""

    def test_linux_environment_points_at_static_sysroot(self):
        env, path = self.emit("linux-x86_64")
        self.assertIn("LLVM_ROOT=", env)
        self.assertIn("KOVA_STATIC_TOOLCHAIN=ON", env)
        self.assertIn(f"KOVA_MUSL_SYSROOT={self.dest.as_posix()}/sysroot", env)
        self.assertIn(f"KOVA_STATIC_TOOLCHAIN_SYSROOT={self.dest.as_posix()}/sysroot/lib", env)
        self.assertEqual(path.strip(), (self.dest / "bin").resolve().as_posix())

    def test_macos_environment_has_no_musl_sysroot(self):
        env, path = self.emit("macos-arm64")
        self.assertIn("LLVM_ROOT=", env)
        self.assertIn("KOVA_STATIC_TOOLCHAIN=ON", env)
        self.assertNotIn("KOVA_MUSL_SYSROOT", env)
        self.assertEqual(path.strip(), (self.dest / "bin").resolve().as_posix())

    def test_windows_environment_uses_forward_slashes_and_path(self):
        env, path = self.emit("windows-x86_64")
        self.assertIn("VCPKG_INSTALLED_DIR=", env)
        self.assertNotIn("\\", env)
        self.assertNotIn("\\", path)
        self.assertIn(f"{self.dest.as_posix()}/vcpkg-installed", env)
        self.assertTrue(path.strip().endswith("/sdk/bin"))

    def test_windows_environment_falls_back_without_vcpkg_toolchain(self):
        env = self.root / "windows.env"
        path = self.root / "windows.path"
        with patch.dict(os.environ, {"VCPKG_INSTALLATION_ROOT": ""}):
            fetcher.emit_github_env(self.dest, "windows-x86_64", env, path)
        text = env.read_text(encoding="utf-8")
        self.assertIn("VCPKG_INSTALLED_DIR=", text)
        self.assertNotIn("KEEL_VCPKG_TOOLCHAIN=", text)


class CacheHitTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("zstd") is None:
            self.skipTest("zstd CLI required")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.archive, self.record = build_sdk_archive(self.root, "linux-x86_64")
        self.lock = fetcher.load_lockfile(LOCKFILE)
        self.lock["targets"] = dict(self.lock["targets"])
        self.lock["targets"]["linux-x86_64"] = self.record
        self.dest = self.root / "cache"
        fetcher.extract_and_verify(
            self.archive, self.dest, "linux-x86_64", self.lock, self.record, shutil.which("zstd")
        )

    def test_cache_hit_emits_environment_without_download(self):
        env = self.root / "github-env"
        path = self.root / "github-path"
        env.touch()
        path.touch()
        with patch.dict(
            os.environ,
            {"GITHUB_ENV": str(env), "GITHUB_PATH": str(path)},
            clear=False,
        ), patch.object(fetcher, "download_record") as download:
            lockfile = self.root / "lock.json"
            lockfile.write_text(json.dumps(self.lock), encoding="utf-8")
            with patch.object(fetcher, "load_lockfile", return_value=self.lock):
                result = fetcher.main(
                    [
                        "--target",
                        "linux-x64",
                        "--dest",
                        str(self.dest),
                        "--lockfile",
                        str(lockfile),
                        "--github-env",
                    ]
                )
        self.assertEqual(result, 0)
        download.assert_not_called()
        self.assertIn("KOVA_MUSL_SYSROOT=", env.read_text(encoding="utf-8"))


class DownloadVerificationTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("zstd") is None:
            self.skipTest("zstd CLI required")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.archive, self.record = build_sdk_archive(self.root, "linux-x86_64")

    def test_download_sha256_mismatch_fails_closed_and_deletes_archive(self):
        bad = dict(self.record)
        bad["sha256"] = "0" * 64
        lock = fetcher.load_lockfile(LOCKFILE)
        lock["targets"] = dict(lock["targets"])
        lock["targets"]["linux-x86_64"] = bad
        lockfile = self.root / "lock.json"
        lockfile.write_text(json.dumps(lock), encoding="utf-8")
        destination = self.root / "cache"
        with patch.object(fetcher, "load_lockfile", return_value=lock), patch.object(
            fetcher,
            "download_record",
            side_effect=lambda record, path: path.write_bytes(self.archive.read_bytes()),
        ):
            result = fetcher.main(
                [
                    "--target",
                    "linux-x86_64",
                    "--dest",
                    str(destination),
                    "--lockfile",
                    str(lockfile),
                ]
            )
        self.assertEqual(result, 1)
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.root.glob("*.part")), [])


class HostToolsTests(unittest.TestCase):
    def test_print_plan_uses_platform_clang_version_and_a_separate_marker(self):
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--host-tools", "--target", "macos-arm64", "--print-plan"],
            capture_output=True, text=True, check=True,
        )
        plan = json.loads(completed.stdout)
        self.assertEqual(plan["llvm_version"], "23.1.5")
        self.assertTrue(plan["dest"].endswith("kova-host-tools-macos-arm64"))
        self.assertTrue(plan["marker"].endswith(fetcher.HOST_TOOLS_MARKER))

    @unittest.skipIf(os.name == "nt" or shutil.which("zstd") is None, "POSIX host tools and zstd required")
    def test_install_flat_archive_with_relative_symlinks_and_export_compiler(self):
        target = "linux-x86_64"
        lock = fetcher.load_lockfile(fetcher.HOST_TOOLS_LOCKFILE, host_tools=True)
        record = lock["targets"][target]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "payload"
            for artifact in record["required_artifacts"]:
                path = source / artifact
                if artifact == "lib/clang":
                    path.mkdir(parents=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if artifact == "bin/clang++":
                        path.symlink_to("clang")
                    else:
                        path.touch(mode=0o755)
            archive = root / "host-tools.tar.zst"
            with tarfile.open(root / "host-tools.tar", "w") as tar:
                tar.add(source, arcname=".")
            subprocess.run(["zstd", "-q", str(root / "host-tools.tar"), "-o", str(archive)], check=True)
            record.update(bytes=archive.stat().st_size, sha256=fetcher.sha256_file(archive), url=archive.as_uri())
            dest = (root / "installed").resolve()
            env_file = root / "env"
            path_file = root / "path"
            args = ["--host-tools", "--target", target, "--dest", str(dest), "--github-env"]
            with patch.object(fetcher, "load_lockfile", return_value=lock), patch.dict(
                os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}
            ):
                self.assertEqual(fetcher.main(args), 0)
                self.assertEqual((dest / "bin/clang++").readlink(), Path("clang"))
                self.assertEqual(
                    env_file.read_text().splitlines(),
                    [
                        f"CC={dest}/bin/clang",
                        f"CXX={dest}/bin/clang++",
                        f"HOST_CLANG_SHA256={record['sha256']}",
                        "HOST_CLANG_VERSION=23.1.6",
                        f"KOVA_HOST_TOOLS_DIR={dest}",
                    ],
                )
                self.assertEqual(path_file.read_text().splitlines(), [str(dest / "bin")])
                (dest / "bin/clang").unlink()
                with redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(fetcher.main([*args, "--verify-only"]), 1)
                self.assertIn("missing a usable bin/clang", output.getvalue())

    def write_fake_clang(self, root: Path, version: str) -> Path:
        binary = root / "bin" / "clang"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(f"#!/bin/sh\necho 'clang version {version} (fixture)'\n", encoding="utf-8")
        binary.chmod(0o755)
        (root / "bin" / "clang++").symlink_to("clang")
        return binary

    def test_reuse_existing_host_tools_exports_all_environment(self):
        lock = fetcher.load_lockfile(fetcher.HOST_TOOLS_LOCKFILE, host_tools=True)
        record = lock["targets"]["linux-x86_64"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_fake_clang(root, record["llvm_version"])
            env_file = root / "github.env"
            path_file = root / "github.path"
            with patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}):
                result = fetcher.main([
                    "--host-tools", "--target", "linux-x86_64",
                    "--dest", str(root / "downloaded"),
                    "--reuse-existing", str(root), "--github-env",
                ])
            self.assertEqual(result, 0)
            self.assertEqual(env_file.read_text().splitlines(), [
                f"CC={root.resolve()}/bin/clang",
                f"CXX={root.resolve()}/bin/clang++",
                f"HOST_CLANG_SHA256={record['sha256']}",
                f"HOST_CLANG_VERSION={record['llvm_version']}",
                f"KOVA_HOST_TOOLS_DIR={root.resolve()}",
            ])
            self.assertEqual(path_file.read_text().splitlines(), [str((root / "bin").resolve())])
            self.assertFalse((root / "downloaded").exists())

    def test_reuse_existing_host_tools_rejects_wrong_version(self):
        lock = fetcher.load_lockfile(fetcher.HOST_TOOLS_LOCKFILE, host_tools=True)
        record = lock["targets"]["linux-x86_64"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_fake_clang(root, "22.1.0")
            with self.assertRaises(fetcher.SdkError):
                fetcher.validate_reusable_host_tools(root, record)


class ReusableSdkTests(unittest.TestCase):
    def make_reusable_sdk(self, root: Path, version: str) -> Path:
        sdk = root / "sdk"
        config = sdk / "lib" / "cmake" / "llvm" / "LLVMConfig.cmake"
        config.parent.mkdir(parents=True)
        config.write_text(f'set(LLVM_PACKAGE_VERSION "{version}")\n', encoding="utf-8")
        libc = sdk / "sysroot" / "lib" / "libc.a"
        libc.parent.mkdir(parents=True)
        libc.write_bytes(b"fixture")
        return sdk

    def test_reuse_existing_sdk_without_llvm_config_binary_exports_all_environment(self):
        lock = fetcher.load_lockfile(LOCKFILE)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sdk = self.make_reusable_sdk(root, lock["llvm_version"])
            env_file = root / "github.env"
            path_file = root / "github.path"
            with patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}):
                result = fetcher.main([
                    "--target", "linux-x86_64", "--dest", str(root / "downloaded"),
                    "--reuse-existing", str(sdk), "--github-env",
                ])
            self.assertEqual(result, 0)
            self.assertEqual(env_file.read_text().splitlines(), [
                f"LLVM_ROOT={sdk.resolve()}",
                "KOVA_STATIC_TOOLCHAIN=ON",
                f"KOVA_SDK_SHA256={lock['targets']['linux-x86_64']['sha256']}",
                f"KOVA_MUSL_SYSROOT={sdk.resolve()}/sysroot",
                f"KOVA_STATIC_TOOLCHAIN_SYSROOT={sdk.resolve()}/sysroot/lib",
            ])
            self.assertEqual(
                (sdk / fetcher.MARKER).read_text(encoding="utf-8"),
                f"{lock['targets']['linux-x86_64']['sha256']}\n",
            )
            self.assertFalse(path_file.exists())
            self.assertFalse((root / "downloaded").exists())

    def test_reuse_existing_sdk_marker_write_permission_error_is_ignored(self):
        lock = fetcher.load_lockfile(LOCKFILE)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sdk = self.make_reusable_sdk(root, lock["llvm_version"])
            with patch.object(Path, "write_text", side_effect=PermissionError("read-only")):
                result = fetcher.main([
                    "--target", "linux-x86_64", "--dest", str(root / "downloaded"),
                    "--reuse-existing", str(sdk),
                ])
            self.assertEqual(result, 0)
            self.assertFalse((sdk / fetcher.MARKER).exists())

    def test_reuse_existing_sdk_version_mismatch_falls_back_to_download(self):
        lock = fetcher.load_lockfile(LOCKFILE)
        record = dict(lock["targets"]["linux-x86_64"])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            reusable = self.make_reusable_sdk(root, "22.1.0")
            source = root / "source"
            write_sdk_tree(source, "linux-x86_64", lock["tag"], record)
            (source / "lib" / "cmake" / "llvm").mkdir(parents=True, exist_ok=True)
            (source / "lib" / "cmake" / "llvm" / "LLVMConfig.cmake").write_text(
                f'set(LLVM_PACKAGE_VERSION "{lock["llvm_version"]}")\n', encoding="utf-8"
            )
            (source / "sysroot" / "lib").mkdir(parents=True, exist_ok=True)
            (source / "sysroot" / "lib" / "libc.a").write_bytes(b"fixture")
            archive = root / "sdk.tar.zst"
            with tarfile.open(root / "sdk.tar", "w") as tar:
                tar.add(source, arcname=".")
            subprocess.run(["zstd", "-q", str(root / "sdk.tar"), "-o", str(archive)], check=True)
            record.update(url=archive.as_uri(), sha256=fetcher.sha256_file(archive), bytes=archive.stat().st_size)
            test_lock = dict(lock)
            test_lock["targets"] = dict(lock["targets"])
            test_lock["targets"]["linux-x86_64"] = record
            destination = root / "downloaded"
            env_file = root / "github.env"
            path_file = root / "github.path"
            with patch.object(fetcher, "load_lockfile", return_value=test_lock), \
                    patch.object(fetcher, "download_record", side_effect=lambda item, path: shutil.copyfile(archive, path)), \
                    patch.dict(os.environ, {"GITHUB_ENV": str(env_file), "GITHUB_PATH": str(path_file)}):
                result = fetcher.main([
                    "--target", "linux-x86_64", "--dest", str(destination),
                    "--reuse-existing", str(reusable), "--github-env",
                ])
            self.assertEqual(result, 0)
            self.assertEqual((destination / "sdk-metadata.json").is_file(), True)
            self.assertIn(f"LLVM_ROOT={destination.resolve()}", env_file.read_text())


class ReleaseDownloadTests(unittest.TestCase):
    class _FakeClock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            return self.now

        def advance(self, seconds):
            self.now += seconds

    class _TrickleResponse(io.BytesIO):
        def __init__(self, payload, clock, delay_per_read=0.0, delays=None):
            super().__init__(payload)
            self.headers = Message()
            self.clock = clock
            self.delay_per_read = delay_per_read
            self.delays = list(delays or ())

        def read1(self, size):
            delay = self.delays.pop(0) if self.delays else self.delay_per_read
            self.clock.advance(delay)
            return super().read1(size)

    class _SteppingClock:
        def __init__(self, step):
            self.now = 0.0
            self.step = step

        def monotonic(self):
            now = self.now
            self.now += self.step
            return now

    class _HttpResponse(io.BytesIO):
        code = 200
        msg = "OK"

        def __init__(self, payload):
            super().__init__(payload)
            self.headers = Message()

        def info(self):
            return self.headers

    def _serve_http(self, handle_get):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                handle_get(self)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def _send_stalled_redirect(self, handler, status, location, peer_closed):
        connection = handler.connection
        connection.settimeout(2)
        connection.sendall(
            f"HTTP/1.1 {status}\r\nLocation: {location}\r\nContent-Length: 100\r\n\r\nx".encode("ascii")
        )
        try:
            if connection.recv(1):
                return
        except ConnectionResetError:
            pass
        except TimeoutError:
            return
        peer_closed.set()

    def test_bearer_header_is_scoped_to_the_initial_github_request(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"GH_TOKEN": "test-gh-token", "GITHUB_TOKEN": "test-fallback-token"}, clear=True
        ):
            for host, expected in (
                ("github.com", "Bearer test-gh-token"),
                ("api.github.com", "Bearer test-gh-token"),
                ("github.com.example.com", None),
                ("release-assets.githubusercontent.com", None),
            ):
                with self.subTest(host=host):
                    response = io.BytesIO(b"asset")
                    response.headers = Message()
                    with patch.object(urllib.request.OpenerDirector, "open", return_value=response) as open_url:
                        url = f"https://{host}/asset"
                        fetcher.download_record({"url": url}, Path(temporary) / "asset")
                    request = open_url.call_args.args[0]
                    self.assertEqual(request.get_header("Authorization"), expected)
                    redirect_url = "https://release-assets.githubusercontent.com/signed-url"
                    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
                        request, None, 302, "Found", Message(), redirect_url
                    )
                    self.assertFalse(redirected.has_header("Authorization"))

    def test_retries_transient_statuses_and_network_errors_with_backoff(self):
        url = "https://github.com/asset"
        response = io.BytesIO(b"asset")
        response.headers = Message()
        failures = [
            urllib.error.HTTPError(url, 429, "rate limited", {}, None),
            urllib.error.HTTPError(url, 503, "unavailable", {}, None),
            urllib.error.URLError("connection reset"),
        ]
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            urllib.request.OpenerDirector, "open", side_effect=[*failures, response]
        ), patch.object(fetcher.time, "sleep") as sleep:
            dest = Path(temporary) / "asset"
            fetcher.download_record({"url": url}, dest)
            self.assertEqual(dest.read_bytes(), b"asset")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])

    def test_wall_clock_deadline_cleans_up_and_retries_a_trickle_response(self):
        url = "https://github.com/asset"
        clock = self._FakeClock()
        slow_response = self._TrickleResponse(b"partial", clock, delay_per_read=1.1)
        success_response = io.BytesIO(b"asset")
        success_response.headers = Message()
        success_response.headers["Content-Length"] = "5"
        destination = Path(tempfile.mkdtemp()) / "asset"
        self.addCleanup(shutil.rmtree, destination.parent)
        original_unlink = Path.unlink
        removed = []

        def recording_unlink(path, missing_ok=False):
            removed.append(path)
            return original_unlink(path, missing_ok=missing_ok)

        with patch.object(fetcher.time, "monotonic", clock.monotonic), patch.object(
            urllib.request.OpenerDirector, "open", side_effect=[slow_response, success_response]
        ), patch.object(fetcher.time, "sleep") as sleep, patch.object(
            Path, "unlink", recording_unlink
        ):
            fetcher.download_record({"url": url}, destination, attempt_timeout=1.0)

        self.assertEqual(destination.read_bytes(), b"asset")
        self.assertIn(destination, removed)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1])

    def test_deadline_expiry_on_final_eof_read_is_rejected_and_retried(self):
        url = "https://github.com/asset"
        clock = self._FakeClock()
        slow_response = self._TrickleResponse(b"asset", clock, delays=(0.6, 0.6))
        success_response = io.BytesIO(b"asset")
        success_response.headers = Message()
        success_response.headers["Content-Length"] = "5"

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            fetcher.time, "monotonic", clock.monotonic
        ), patch.object(
            urllib.request.OpenerDirector, "open", side_effect=[slow_response, success_response]
        ), patch.object(fetcher.time, "sleep") as sleep:
            destination = Path(temporary) / "asset"
            fetcher.download_record({"url": url}, destination, attempt_timeout=1.0)
            self.assertEqual(destination.read_bytes(), b"asset")

        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1])

    def test_request_timeout_is_capped_by_attempt_deadline(self):
        url = "https://github.com/asset"
        clock = self._SteppingClock(step=0.125)
        response = self._HttpResponse(b"asset")
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            fetcher.time, "monotonic", clock.monotonic
        ), patch.object(fetcher._DeadlineHTTPSHandler, "https_open", return_value=response) as open_url:
            destination = Path(temporary) / "asset"
            fetcher.download_record({"url": url}, destination, attempt_timeout=1.0)

        self.assertEqual(open_url.call_args.args[0].timeout, 0.875)

    def test_trickling_header_line_times_out_and_closes_before_retry(self):
        requests = []
        peer_closed = threading.Event()
        header_completed = threading.Event()

        def handle_get(handler):
            requests.append(handler.path)
            connection = handler.connection
            if len(requests) > 1:
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nasset")
                return

            # Keep one readline blocked while making progress more often than
            # the socket inactivity timeout. Observe client EOF between bytes.
            connection.settimeout(0.04)
            try:
                connection.sendall(b"HTTP/1.1 200 OK\r\nX-Trickle: ")
                for _ in range(40):
                    try:
                        if not connection.recv(1):
                            peer_closed.set()
                            return
                    except TimeoutError:
                        connection.sendall(b"x")
                header_completed.set()
                connection.sendall(b"\r\nContent-Length: 0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                peer_closed.set()

        url = f"{self._serve_http(handle_get)}/asset"
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"no_proxy": "127.0.0.1"}, clear=True
        ), patch.object(fetcher, "DOWNLOAD_SOCKET_TIMEOUT_SECONDS", 0.25), patch.object(
            fetcher.time, "sleep"
        ) as sleep:
            destination = Path(temporary) / "asset"
            started = time.monotonic()
            fetcher.download_record({"url": url}, destination, attempt_timeout=0.5)
            elapsed = time.monotonic() - started
            self.assertEqual(destination.read_bytes(), b"asset")

        self.assertGreaterEqual(elapsed, 0.45)
        self.assertLess(elapsed, 1.2)
        self.assertTrue(peer_closed.wait(1))
        self.assertFalse(header_completed.is_set())
        self.assertEqual(requests, ["/asset", "/asset"])
        sleep.assert_called_once_with(1)

    def test_late_response_headers_are_retried_before_opening_the_destination(self):
        clock = self._FakeClock()
        late_response = self._HttpResponse(b"too late")
        success_response = self._HttpResponse(b"asset")
        responses = iter((late_response, success_response))

        def open_response(request):
            response = next(responses)
            if response is late_response:
                clock.advance(1.25)
            return response

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            fetcher.time, "monotonic", clock.monotonic
        ), patch.object(fetcher._DeadlineHTTPSHandler, "https_open", side_effect=open_response), patch.object(
            fetcher.time, "sleep"
        ) as sleep, patch.object(Path, "open", autospec=True, side_effect=Path.open) as open_file:
            destination = Path(temporary) / "asset"
            fetcher.download_record({"url": "https://github.com/asset"}, destination, attempt_timeout=1.0)
            open_file.assert_called_once_with(destination, "wb")
            self.assertEqual(destination.read_bytes(), b"asset")

        self.assertTrue(late_response.closed)
        self.assertTrue(success_response.closed)
        sleep.assert_called_once_with(1)

    def test_redirect_hops_share_an_attempt_deadline_and_retry_with_a_fresh_budget(self):
        clock = self._FakeClock()
        release = "https://github.com/asset"
        cdn = "https://release-assets.githubusercontent.com/asset"
        edge = "https://cdn.example.com/asset"
        unused = "https://alternate-cdn.example.com/asset"
        hops = iter((
            (0.25, 302, cdn), (0.25, 307, edge), (0.5, 302, unused),
            (0.25, 302, cdn), (0.0, 200, None),
        ))
        opened = []
        responses = []

        def open_hop(request):
            opened.append((request.full_url, request.timeout, request.get_header("Authorization")))
            delay, status, location = next(hops)
            clock.advance(delay)
            headers = Message()
            if location is not None:
                headers["Location"] = location
            body = io.BytesIO(b"asset" if status == 200 else b"")
            response = urllib.response.addinfourl(body, headers, request.full_url, status)
            response.msg = "OK" if status == 200 else "Redirect"
            responses.append(response)
            return response

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            fetcher.time, "monotonic", clock.monotonic
        ), patch.object(fetcher._DeadlineHTTPSHandler, "https_open", side_effect=open_hop), patch.object(
            fetcher.time, "sleep"
        ) as sleep, patch.dict(os.environ, {"GH_TOKEN": "test-token"}, clear=True):
            destination = Path(temporary) / "asset"
            fetcher.download_record({"url": release}, destination, attempt_timeout=1.0)
            self.assertEqual(destination.read_bytes(), b"asset")

        self.assertEqual(opened, [
            (release, 1.0, "Bearer test-token"), (cdn, 0.75, None), (edge, 0.5, None),
            (release, 1.0, "Bearer test-token"), (cdn, 0.75, None),
        ])
        self.assertTrue(all(response.closed for response in responses))
        sleep.assert_called_once_with(1)

    def test_redirect_closes_stalled_body_before_opening_next_hop(self):
        requests = []
        peer_closed = threading.Event()

        def handle_get(handler):
            requests.append(handler.path)
            if handler.path == "/release":
                self._send_stalled_redirect(handler, "302 Found", "/asset", peer_closed)
            elif peer_closed.wait(0.5):
                handler.connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nasset")

        url = f"{self._serve_http(handle_get)}/release"
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"no_proxy": "127.0.0.1"}, clear=True
        ), patch.object(fetcher.time, "sleep") as sleep:
            destination = Path(temporary) / "asset"
            fetcher.download_record({"url": url}, destination, attempt_timeout=0.75)
            self.assertEqual(destination.read_bytes(), b"asset")

        self.assertEqual(requests, ["/release", "/asset"])
        self.assertTrue(peer_closed.is_set())
        sleep.assert_not_called()

    def test_redirect_limits_close_responses_with_stalled_bodies(self):
        for repeat, limit in (
            (True, urllib.request.HTTPRedirectHandler.max_repeats),
            (False, urllib.request.HTTPRedirectHandler.max_redirections),
        ):
            with self.subTest(repeat=repeat):
                closures = []

                def handle_get(handler):
                    if len(closures) > limit:
                        handler.connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                        return
                    peer_closed = threading.Event()
                    closures.append(peer_closed)
                    location = handler.path if repeat else f"/{len(closures)}"
                    self._send_stalled_redirect(handler, "308 Permanent Redirect", location, peer_closed)

                url = f"{self._serve_http(handle_get)}/0"
                with tempfile.TemporaryDirectory() as temporary, patch.dict(
                    os.environ, {"no_proxy": "127.0.0.1"}, clear=True
                ), patch.object(fetcher.time, "sleep") as sleep:
                    destination = Path(temporary) / "asset"
                    with self.assertRaisesRegex(fetcher.SdkError, "infinite loop"):
                        fetcher.download_record({"url": url}, destination, attempt_timeout=1.5)
                    self.assertFalse(destination.exists())

                self.assertEqual(len(closures), limit + 1)
                for peer_closed in closures:
                    self.assertTrue(peer_closed.wait(1))
                sleep.assert_not_called()

    def test_every_expired_attempt_fails_with_a_clear_timeout_message(self):
        url = "https://github.com/asset"
        clock = self._FakeClock()
        responses = [
            self._TrickleResponse(b"partial", clock, delay_per_read=1.1)
            for _ in range(4)
        ]
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            fetcher.time, "monotonic", clock.monotonic
        ), patch.object(urllib.request.OpenerDirector, "open", side_effect=responses) as open_url, patch.object(
            fetcher.time, "sleep"
        ) as sleep:
            destination = Path(temporary) / "asset"
            with self.assertRaisesRegex(fetcher.SdkError, "wall-clock deadline"):
                fetcher.download_record({"url": url}, destination, attempt_timeout=1.0)
            self.assertFalse(destination.exists())

        self.assertEqual(open_url.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])

    def test_does_not_retry_a_missing_asset(self):
        url = "https://github.com/asset"
        error = urllib.error.HTTPError(url, 404, "missing", {}, None)
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            urllib.request.OpenerDirector, "open", side_effect=error
        ) as open_url:
            dest = Path(temporary) / "asset"
            with self.assertRaisesRegex(fetcher.SdkError, "404"):
                fetcher.download_record({"url": url}, dest)
            self.assertFalse(dest.exists())
        open_url.assert_called_once()


if __name__ == "__main__":
    unittest.main()
