"""Check SDK packaging and native/Wasm output isolation."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from precompile_std import SDK_ABI, publish, seal_generation, write_archive


def sdk_tool(key, fallback):
    build = Path(os.environ.get("KOVA_BUILD_DIR", ROOT / "build"))
    config = build / "CMakeCache.txt"
    if config.is_file():
        for line in config.read_text().splitlines():
            if line.startswith(f"{key}:FILEPATH="):
                value = line.split("=", 1)[1]
                if Path(value).is_file():
                    return value
    return fallback


def native_sdk_target():
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
    if sys.platform == "darwin":
        return ("arm64" if arch == "aarch64" else arch) + "-apple-darwin"
    if os.name == "nt":
        return arch + "-pc-windows-msvc"
    sysroot = os.environ.get("KOVA_STATIC_TOOLCHAIN_SYSROOT")
    libc = "musl" if sysroot and (Path(sysroot) / "libc.a").is_file() else "gnu"
    return f"{arch}-unknown-linux-{libc}"


def depfile_prerequisites(depfile):
    """Decode the single rule emitted by hcd_write_depfile."""
    _, _, sources = depfile.read_text(encoding="utf-8").partition(": ")
    paths = set()
    word = []
    slashes = 0
    for char in sources.rstrip("\n") + " ":
        if char == "\\":
            slashes += 1
            continue
        # hcd_depfile_path doubles backslashes before a delimiter or
        # quoted character, then adds one more to quote the character.
        quoted = char in " \t#:"
        word.append("\\" * (slashes // 2 if quoted else slashes))
        if char in " \t" and slashes % 2 == 0:
            path = "".join(word).replace("$$", "$")
            if path:
                paths.add(Path(path))
            word.clear()
        else:
            word.append(char)
        slashes = 0
    return paths


class StageBSdkTests(unittest.TestCase):
    def test_depfile_prerequisites_with_spaces(self):
        with tempfile.TemporaryDirectory() as directory:
            depfile = Path(directory) / "consumer.d"
            depfile.write_text(
                r"C:/build\ dir/out.exe: C:/SDK\ cache/lib\ \#1$$.a C:/src/main.kova" + "\n",
                encoding="utf-8",
            )
            self.assertEqual(depfile_prerequisites(depfile), {
                Path("C:/SDK cache/lib #1$.a"), Path("C:/src/main.kova"),
            })

    def test_unused_battery_does_not_change_binary(self):
        for target in ("native", "wasm32-unknown-unknown"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                self.check_unused_battery(Path(directory), target)


    def check_unused_battery(self, tmp_path, target):
        kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
        std = tmp_path / "std"
        used = std / "used_battery"
        used.mkdir(parents=True)
        (used / "used_battery.kova").write_text(
            "package std.used_battery\npub fn answer() -> i64 { return 42 }\n",
            encoding="utf-8",
        )
        source = kova.source("used.kova", "import std.used_battery.{answer}\nfn main() -> i64 { return answer() - 42 }\n")
        output = tmp_path / ("used.exe" if target == "native" else "used.wasm")
        flags = [] if target == "native" else [f"--target={target}"]
        command = ("build", source, "--release", *flags, "-o", output)
        with patch.dict(os.environ, {"KOVA_STD_DIR": str(std), "KEEL_NO_CACHE": "1"}):
            kova.run(*command)
        baseline = output.read_bytes()
        assert baseline
        if target.startswith("wasm"):
            assert baseline.startswith(b"\x00asm")
        else:
            subprocess.run([output], check=True, timeout=30)

        battery = std / "unused_battery"
        battery.mkdir()
        (battery / "unused_battery.kova").write_text(
            "package std.unused_battery\npub fn unreferenced() -> i64 { return 1384 }\n",
            encoding="utf-8",
        )
        output.unlink()
        with patch.dict(os.environ, {"KOVA_STD_DIR": str(std), "KEEL_NO_CACHE": "1"}):
            kova.run(*command)
        assert output.read_bytes() == baseline


    def test_offline_sdk_archive_layout(self):
        directory = Path(os.environ.get("KOVA_STD_SDK", ROOT / "build/std-sdk"))
        archives = sorted(directory.glob("kova-std-*.tar.gz"))
        if not archives:
            self.skipTest("build std-precompile or set KOVA_STD_SDK")
        for archive in archives:
            triple = archive.name.removeprefix("kova-std-").removesuffix(".tar.gz")
            cache = f"std/cache/{triple}"
            with tarfile.open(archive) as package:
                assert package.getnames() == sorted(package.getnames())
                assert all(item.isfile() and item.mtime == 0 for item in package.getmembers())
                assert len(package.extractfile("index/std_capability_index.json").read()) <= 550
                assert b"JsonCursor.expect_eof" in package.extractfile("index/std/std.json.txt").read()
                manifest = package.extractfile(f"{cache}/packages.json").read()
                records = json.loads(manifest)
                generation = f"{cache}/generations/{hashlib.sha256(manifest).hexdigest()}"
                assert package.extractfile(f"{generation}/packages.json").read() == manifest
                assert records["target"] == triple
                assert records["abi"] == SDK_ABI
                assert {"std.archive.tar", "std.http", "std.decimal"} <= records["packages"].keys()
                for name, row in records["packages"].items():
                    metadata = json.load(package.extractfile(f"{generation}/{row['bmeta']}"))
                    assert metadata["version"] in (1, 2) and metadata["fingerprint"]
                    archive_bytes = package.extractfile(f"{generation}/{row['archive']}").read()
                    assert archive_bytes.startswith(b"!<arch>\n"), name
                    assert hashlib.sha256(archive_bytes).hexdigest() == row["archive_sha256"], name
                    if "comptime" in row:
                        companion = package.extractfile(f"{generation}/{row['comptime']}").read()
                        assert companion
                        assert hashlib.sha256(companion).hexdigest() == row["comptime_sha256"], name

    def test_consumer_links_precompiled_sdk(self):
        for target in (native_sdk_target(), "wasm32-unknown-unknown"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                self.check_consumer_sdk(Path(directory).resolve(), target)

    def check_consumer_sdk(self, root, target):
        kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(strict=True), root)
        packages = {
            "sdk_ready": "pub fn answer() -> i64 { return 41 }\n",
            "sdk_generic": "pub comptime fn width(value: i64) -> i64 { return value }\n"
                           "pub fn identity[T](value: T) -> T { return value }\n"
                           "pub fn one() -> i64 { return 1 }\n",
            "sdk_uncached": "pub fn zero() -> i64 { return 0 }\n",
        }
        (root / "contracts").mkdir()
        (root / "contracts/std_core_manifest.json").write_text(json.dumps({
            "packages": {f"std.{name}": {"tier": "battery"} for name in packages},
        }))
        for name, body in packages.items():
            module = root / "std" / name
            module.mkdir(parents=True)
            (module / f"{name}.kova").write_text(f"package std.{name}\n{body}")
        precompile = [
            sys.executable, "-B", ROOT / "scripts/precompile_std.py", "--root", root, "--out", root,
            "--target", target, "--kova", kova.executable,
            "--ar", sdk_tool("KEEL_WASM_AR", "ar"), "--clang", sdk_tool("KEEL_WASM_CLANG", "clang"),
            "--package", "std.sdk_ready", "--package", "std.sdk_generic",
        ]
        result = subprocess.run(precompile, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stderr.decode()
        cache = root / "std/cache" / target
        manifest = cache / "packages.json"
        manifest_bytes = manifest.read_bytes()
        records = json.loads(manifest_bytes)
        generation = cache / "generations" / hashlib.sha256(manifest_bytes).hexdigest()
        ready = root / "std/sdk_ready/sdk_ready.kova"
        generic = root / "std/sdk_generic/sdk_generic.kova"
        uncached = root / "std/sdk_uncached/sdk_uncached.kova"
        fallback_source = ready.read_text()
        ready.unlink()
        source = kova.source("consumer.kova", "import std.sdk_ready.{answer}\n"
                             "import std.sdk_generic.{identity, one}\nimport std.sdk_uncached.{zero}\n"
                             "fn main() -> i64 { return identity[i64](answer()) + one() + zero() - 42 }\n")
        wasm = target.startswith("wasm")
        output = root / ("consumer.wasm" if wasm else "consumer.exe")
        depfile = root / "consumer.d"
        with patch.dict(os.environ, {"KOVA_STD_DIR": str(root / "std"), "KEEL_NO_CACHE": "1"}):
            # The host build uses the native default target on macOS and Windows.
            target_flags = [f"--target={target}"] if wasm or sys.platform.startswith("linux") else []
            # The driver normalizes host triples before SDK selection. Pin
            # the link ABI as well, including on hosts with a bundled sysroot.
            if sys.platform.startswith("linux") and not wasm:
                target_flags.append("--libc=" + target.rsplit("-", 1)[1])
            command = ("build", source, *target_flags, f"--emit-depfile={depfile}", "-o", output)
            kova.run(*command)
            dependencies = depfile_prerequisites(depfile)
            for name, row in records["packages"].items():
                assert (generation / row["bmeta"]).resolve() in dependencies, name
                assert (generation / row["archive"]).resolve() in dependencies, name
            assert generic in dependencies and uncached in dependencies
            assert ready not in dependencies
            if wasm:
                assert output.read_bytes().startswith(b"\x00asm")
            else:
                subprocess.run([output], check=True, capture_output=True, timeout=30)

            generic_row = records["packages"]["std.sdk_generic"]
            generic_archive = (generation / generic_row["archive"]).resolve()
            companion = generation / generic_row["comptime"]
            original_companion = companion.read_bytes()
            assert b"\n" in original_companion
            # Preserve the metadata fingerprint prefix while changing the body.
            companion.write_bytes(original_companion + b"\n// tampered\n")
            kova.run(*command)
            dependencies = depfile_prerequisites(depfile)
            assert generic.resolve() in dependencies
            assert generic_archive not in dependencies
            if not wasm:
                subprocess.run([output], check=True, capture_output=True, timeout=30)
            companion.unlink()
            kova.run(*command)
            assert generic_archive not in depfile_prerequisites(depfile)
            companion.write_bytes(original_companion)

            generic.write_text(generic.read_text().replace("return 1", "return 2"))
            kova.run(*command)
            dependencies = depfile_prerequisites(depfile)
            row = records["packages"]["std.sdk_ready"]
            original_archive = generation / row["archive"]
            assert original_archive in dependencies
            assert generic_archive not in dependencies
            if not wasm:
                result = subprocess.run([output], capture_output=True, timeout=30)
                assert result.returncode == 1

            # A linker holding the paths from the first build can still open
            # exactly the bytes it validated after another SDK is published.
            original_bytes = original_archive.read_bytes()
            assert hashlib.sha256(original_bytes).hexdigest() == row["archive_sha256"]
            ready.write_text(fallback_source.replace("return 41", "return 43"))
            result = subprocess.run(precompile, capture_output=True, timeout=90)
            assert result.returncode == 0, result.stderr.decode()
            new_manifest = manifest.read_bytes()
            new_generation = cache / "generations" / hashlib.sha256(new_manifest).hexdigest()
            new_archive = new_generation / row["archive"]
            assert new_generation != generation
            assert new_archive.read_bytes() != original_bytes
            assert original_archive.read_bytes() == original_bytes
            assert (generation / "packages.json").read_bytes() == manifest_bytes
            kova.run(*command)
            assert new_archive.resolve() in depfile_prerequisites(depfile)

            # Swap in a well-formed archive with the wrong digest.
            new_archive.write_bytes(original_bytes)
            kova.run(*command)
            dependencies = depfile_prerequisites(depfile)
            assert ready in dependencies
            assert new_archive.resolve() not in dependencies
            if not wasm:
                result = subprocess.run([output], capture_output=True, timeout=30)
                assert result.returncode == 3

            for key, value in (("abi", -1), ("target", "different-target-abi")):
                with self.subTest(mismatch=key):
                    changed = json.dumps({**records, key: value}).encode()
                    wrong_generation = cache / "generations" / hashlib.sha256(changed).hexdigest()
                    wrong_generation.mkdir()
                    (wrong_generation / manifest.name).write_bytes(changed)
                    manifest.write_bytes(changed)
                    kova.run(*command)
                    dependencies = depfile_prerequisites(depfile)
                    assert ready in dependencies
                    assert not any(cache in path.parents for path in dependencies)

    def test_concurrent_publication_serializes_cache_and_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            triple = "arm64-apple-darwin"
            relative = Path("std/cache") / triple
            final_cache = root / relative
            final_cache.parent.mkdir(parents=True)
            final_archive = root / "sdk.tar.gz"
            index = root / "index"
            (index / "std").mkdir(parents=True)
            (index / "std/x.stale.txt").write_text("stale\n")
            (index / "std_capability_index.json").write_text("{}\n")
            (index / "std_capability_files.txt").write_text("std_capability_index.json\n")

            def stage(label):
                cache = root / label / relative
                cache.mkdir(parents=True)
                (cache / "packages.json").write_text(label)
                generation = seal_generation(cache)
                archive = root / label / "sdk.tar.gz"
                write_archive(archive, cache, index, triple)
                return cache, archive, generation

            first_cache, first_archive, first_generation = stage("first")
            second_cache, second_archive, second_generation = stage("second")
            first_locked = Event()
            release_first = Event()
            second_started = Event()
            second_locked = Event()
            replace = Path.replace

            def delayed_replace(path, destination):
                if path == first_archive:
                    first_locked.set()
                    assert release_first.wait(10)
                if path == second_archive:
                    second_locked.set()
                return replace(path, destination)

            def second_publish():
                second_started.set()
                publish(second_cache, second_archive, final_cache, final_archive)

            with patch.object(Path, "replace", delayed_replace), ThreadPoolExecutor(2) as workers:
                first = workers.submit(publish, first_cache, first_archive, final_cache, final_archive)
                try:
                    assert first_locked.wait(10)
                    second = workers.submit(second_publish)
                    assert second_started.wait(10)
                    assert not second_locked.wait(0.2)
                finally:
                    release_first.set()
                first.result()
                second.result()
            assert (final_cache / "packages.json").read_text() == "second"
            assert (final_cache / "generations" / first_generation.name / "packages.json").read_text() == "first"
            second_manifest = f"{relative.as_posix()}/generations/{second_generation.name}/packages.json"
            with tarfile.open(final_archive) as sdk:
                assert sdk.extractfile(f"{relative.as_posix()}/packages.json").read() == b"second"
                assert sdk.extractfile(second_manifest).read() == b"second"
                assert sdk.getnames() == [
                    "index/std_capability_index.json", second_manifest, f"{relative.as_posix()}/packages.json",
                ]
