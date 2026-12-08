"""Unit coverage for scripts/native_sdk_pack.py."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/native_sdk_pack.py"
sys.path.insert(0, str(ROOT / "scripts"))
import native_sdk_pack as sdk


HEADER = """\
#ifndef LLVM_BRIDGE_H
#define LLVM_BRIDGE_H
#define KEEL_LLVM_BRIDGE_ABI_VERSION 7
#endif
"""


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.build = self.root / "build"
        self.build.mkdir()
        self.write("compiler/backend/llvm/bridge/llvm_bridge.h", HEADER)
        self.write("compiler/backend/llvm/bridge/detail/abi.hpp", "#pragma once\n")
        self.library = self.write("build/libkeel_llvm_bridge.a", b"!<arch>\nbridge")
        self.response = self.write("build/keel_backend_libs.rsp", "-lc++\n")
        self.out = self.root / "dist" / "native-sdk.tar.gz"

    def write(self, relative: str, contents: str | bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, str):
            contents = contents.encode()
        path.write_bytes(contents)
        return path

    def pack(self, *, out: Path | None = None, **changes) -> dict:
        arguments = {
            "root": self.root,
            "build_dir": self.build,
            "target": "macos-arm64",
            "abi_version": 7,
            "out": out or self.out,
            **changes,
        }
        return sdk.pack(**arguments)

    def members(self, archive: Path | None = None) -> dict[str, bytes]:
        archive = archive or self.out
        if str(archive).endswith(".tar.zst"):
            from compression import zstd
            stream = zstd.ZstdFile(archive, mode="rb")
            context = tarfile.open(fileobj=stream, mode="r:")
        else:
            context = tarfile.open(archive, mode="r:gz")
        with context as package:
            names = package.getnames()
            self.assertEqual(len({name.split("/", 1)[0] for name in names}), 1)
            return {
                member.name.split("/", 1)[1]: package.extractfile(member).read()
                for member in package.getmembers()
                if member.isfile()
            }


class PackTests(Fixture):
    def test_manifest_layout_and_checksums(self):
        manifest = self.pack()
        contents = self.members()
        self.assertEqual(manifest["schema"], sdk.MANIFEST_SCHEMA)
        self.assertEqual(manifest["abi_version"], 7)
        self.assertEqual(manifest["target"], "macos-arm64")
        self.assertEqual(manifest["target_triple"], "aarch64-apple-darwin")
        self.assertEqual(set(contents), {
            "manifest.json",
            "include/llvm_bridge.h",
            "include/llvm_bridge/detail/abi.hpp",
            "lib/libkeel_llvm_bridge.a",
            "keel_backend_libs.rsp",
        })
        self.assertEqual(json.loads(contents["manifest.json"]), manifest)
        for record in manifest["files"]:
            data = contents[record["path"]]
            self.assertEqual(record["size"], len(data))
            self.assertEqual(record["sha256"], hashlib.sha256(data).hexdigest())

    def test_public_header_copy_takes_precedence(self):
        self.write("runtime/abi/include/keel/runtime/llvm_bridge.h", HEADER)
        with (self.root / "compiler/backend/llvm/bridge/llvm_bridge.h").open("w") as stream:
            stream.write(HEADER.replace("7", "8"))
        manifest = self.pack()
        contents = self.members()
        self.assertIn("include/keel/runtime/llvm_bridge.h", contents)
        self.assertNotIn("include/llvm_bridge.h", contents)
        self.assertIn("include/llvm_bridge/detail/abi.hpp", contents)
        self.assertEqual(manifest["abi_version"], 7)

    def test_reproducible_across_paths_and_mtimes(self):
        self.pack()
        first = self.out.read_bytes()
        other_root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(other_root))
        for path in ("compiler/backend/llvm/bridge/llvm_bridge.h", "compiler/backend/llvm/bridge/detail/abi.hpp"):
            (other_root / path).parent.mkdir(parents=True, exist_ok=True)
            (other_root / path).write_bytes((self.root / path).read_bytes())
        (other_root / "build").mkdir()
        (other_root / "build/libkeel_llvm_bridge.a").write_bytes(self.library.read_bytes())
        (other_root / "build/keel_backend_libs.rsp").write_bytes(self.response.read_bytes())
        os.utime(other_root / "compiler/backend/llvm/bridge/llvm_bridge.h", (1, 1))
        second_out = other_root / "second.tar.gz"
        sdk.pack(
            root=other_root, build_dir=other_root / "build", target="macos-arm64",
            abi_version=7, out=second_out,
        )
        self.assertEqual(first, second_out.read_bytes())

    def test_abi_mismatch_and_ambiguous_inputs_fail(self):
        with self.assertRaisesRegex(sdk.PackError, "does not match --abi-version"):
            self.pack(abi_version=8)
        self.write("build/one/keel_backend_libs.rsp", "-lm\n")
        with self.assertRaisesRegex(sdk.PackError, "ambiguous backend response"):
            self.pack()
        explicit = self.write("private/top.rsp", "-lc++\n")
        self.pack(backend_rsp=explicit)

    def test_explicit_artifacts_and_windows_naming(self):
        library = self.write("private/keel_llvm_bridge.lib", b"archive")
        manifest = self.pack(
            target="windows-x86_64", bridge_lib=library, backend_rsp=self.response
        )
        self.assertEqual(manifest["target_triple"], "x86_64-pc-windows-msvc")
        self.assertIn("lib/keel_llvm_bridge.lib", self.members())

    def test_manifest_symlink_is_rejected(self):
        header = self.root / "compiler/backend/llvm/bridge/llvm_bridge.h"
        target = self.root / "other.h"
        target.write_text(HEADER)
        header.unlink()
        header.symlink_to(target)
        with self.assertRaisesRegex(sdk.PackError, "regular file"):
            self.pack()

    def test_public_header_without_bridge_copy_is_packaged(self):
        (self.root / "compiler/backend/llvm/bridge/llvm_bridge.h").unlink()
        self.write("runtime/abi/include/keel/runtime/llvm_bridge.h", HEADER)
        manifest = self.pack()
        self.assertEqual(manifest["abi_version"], 7)
        self.assertIn("include/keel/runtime/llvm_bridge.h", self.members())

    def test_library_symlink_is_rejected(self):
        actual = self.root / "real.a"
        actual.write_bytes(self.library.read_bytes())
        self.library.unlink()
        self.library.symlink_to(actual)
        with self.assertRaisesRegex(sdk.PackError, "regular file"):
            self.pack()

    def test_tar_zst_roundtrip(self):
        out = self.root / "native-sdk.tar.zst"
        self.pack(out=out)
        self.assertEqual(set(self.members(out)), {
            "manifest.json", "include/llvm_bridge.h",
            "include/llvm_bridge/detail/abi.hpp",
            "lib/libkeel_llvm_bridge.a", "keel_backend_libs.rsp",
        })
        with tempfile.TemporaryDirectory() as temporary:
            extracted = sdk.extract_directory(out, Path(temporary))
            self.assertEqual(
                sdk.verify_directory(extracted, expected_abi=7)["target"], "macos-arm64"
            )

    def test_unsupported_archive_suffix(self):
        with self.assertRaisesRegex(sdk.PackError, "must end in"):
            self.pack(out=self.root / "sdk.zip")

    def test_cli_without_abi_version_is_a_usage_error(self):
        with redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit):
                sdk.main([
                    "pack", "--root", str(self.root), "--build-dir", str(self.build),
                    "--target", "linux-x86_64", "--out", str(self.out),
                ])
        self.assertIn("--abi-version", error.getvalue())


class VerifyTests(Fixture):
    def test_extract_and_verify(self):
        self.pack()
        with tempfile.TemporaryDirectory() as temporary:
            extracted = sdk.extract_directory(self.out, Path(temporary))
            manifest = sdk.verify_directory(extracted, expected_abi=7)
            self.assertEqual(manifest["target"], "macos-arm64")
            (extracted / "extra.txt").write_text("unexpected")
            with self.assertRaisesRegex(sdk.PackError, "unexpected package files"):
                sdk.verify_directory(extracted, expected_abi=7)

    def test_tampered_size_and_missing_files(self):
        self.pack()
        with tempfile.TemporaryDirectory() as temporary:
            extracted = sdk.extract_directory(self.out, Path(temporary))
            library = extracted / "lib/libkeel_llvm_bridge.a"
            library.write_bytes(library.read_bytes() + b"tampered")
            with self.assertRaisesRegex(sdk.PackError, "SHA-256 mismatch"):
                sdk.verify_directory(extracted, expected_abi=7)
            library.unlink()
            with self.assertRaisesRegex(sdk.PackError, "missing package file"):
                sdk.verify_directory(extracted, expected_abi=7)

    def test_abi_check_and_manifest_validation(self):
        self.pack()
        manifest_path = self.out
        with tempfile.TemporaryDirectory() as temporary:
            extracted = sdk.extract_directory(manifest_path, Path(temporary))
            with self.assertRaisesRegex(sdk.PackError, "does not match expected"):
                sdk.verify_directory(extracted, expected_abi=8)

            document = json.loads((extracted / "manifest.json").read_text())
            for mutation in (
                lambda value: value.update(schema="wrong"),
                lambda value: value.update(target="linux-sparc"),
                lambda value: value["files"][0].update(path="../escape"),
                lambda value: value["files"][0].update(sha256="A" * 64),
            ):
                with self.subTest(mutation=mutation):
                    changed = json.loads(json.dumps(document))
                    mutation(changed)
                    (extracted / "manifest.json").write_text(json.dumps(changed))
                    with self.assertRaises(sdk.PackError):
                        sdk.verify_directory(extracted, expected_abi=7)

    def test_rejects_symlinks_and_multiple_roots(self):
        for member, message in (
            (tarfile.TarInfo("sdk/link"), "links are not supported"),
            (tarfile.TarInfo("other/file"), "exactly one top-level directory"),
        ):
            with self.subTest(member=member.name), tempfile.TemporaryDirectory() as temporary:
                archive = Path(temporary) / "bad.tar.gz"
                with tarfile.open(archive, "w:gz") as package:
                    if member.name.startswith("other"):
                        first = tarfile.TarInfo("sdk")
                        first.type = tarfile.DIRTYPE
                        package.addfile(first)
                        second = tarfile.TarInfo(member.name)
                        second.size = 0
                        package.addfile(second, io.BytesIO(b""))
                    else:
                        root = tarfile.TarInfo("sdk")
                        root.type = tarfile.DIRTYPE
                        package.addfile(root)
                        member.type = tarfile.SYMTYPE
                        member.linkname = "target"
                        package.addfile(member, io.BytesIO(b""))
                with self.assertRaisesRegex(sdk.PackError, message):
                    sdk.extract_directory(archive, Path(temporary) / "out")

    def test_cli_uses_environment_override(self):
        self.pack()
        with tempfile.TemporaryDirectory() as temporary:
            extracted = sdk.extract_directory(self.out, Path(temporary))
            output = io.StringIO()
            with patch.dict(os.environ, {"KOVA_NATIVE_SDK_DIR": str(extracted)}), redirect_stdout(output):
                self.assertEqual(sdk.main(["verify", "--abi-version", "7"]), 0)
            self.assertIn("verified macos-arm64 ABI 7", output.getvalue())
            with patch.dict(os.environ, {"KOVA_NATIVE_SDK_DIR": str(extracted)}), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(sdk.main(["verify", "--abi-version", "8"]), 1)
        with patch.dict(os.environ, {}, clear=True), redirect_stderr(io.StringIO()):
            self.assertEqual(sdk.main(["verify"]), 2)

    def test_cli_pack_and_script_entry(self):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "pack",
             "--root", str(self.root), "--build-dir", str(self.build),
             "--target", "linux-x86_64", "--abi-version", "7", "--out", str(self.out)],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("packed linux-x86_64 ABI 7", result.stdout)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "verify", str(self.out), "--abi-version", "7"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
