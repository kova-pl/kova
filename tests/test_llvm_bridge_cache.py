"""Exercise the cache CLI with a compiler that only writes test artifacts."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
HEADER = Path("compiler/backend/llvm/bridge/llvm_bridge.h")
SOURCE = Path("compiler/backend/llvm/bridge/emit.cpp")
RELOCATOR = Path("runtime/native/hotpatch_reloc_core.h")
ARTIFACT = (
    b"!<arch>\nbridge.o/       0           0     0     644     26        `\n"
    b"fake LLVM bridge artifact\n"
)
# With a 25-byte member the last newline is padding.
ODD_ARCHIVE = ARTIFACT.replace(b"26        `\n", b"25        `\n", 1)
MALFORMED_ARCHIVES = (
    (ARTIFACT[:40], "invalid ar member header"),
    (ARTIFACT.replace(b"`\n", b"xx", 1), "invalid ar member header"),
    (ARTIFACT.replace(b"26        `\n", b"+26       `\n", 1), "invalid ar member size"),
    (ARTIFACT.replace(b"bridge.o/       ", b"#1/27           ", 1), "invalid ar extended name length"),
    (ARTIFACT[:-1], "truncated ar member data"),
    (ODD_ARCHIVE[:-1], "invalid ar member padding"),
    (ODD_ARCHIVE[:-1] + b"x", "invalid ar member padding"),
)
# Produced by llvm-ar --format=gnu crsT artifact bridge.o.
THIN_ARCHIVE = (
    b"!<thin>\n//                                              10        `\n"
    b"bridge.o/\n/0              0           0     0     644     26        `\n"
)
FAKE_COMPILER = f"""\
from pathlib import Path
import sys
import time

archive = {ARTIFACT!r}
thin_archive = {THIN_ARCHIVE!r}
""" + """\

def archive_source(source):
    contents = source.read_bytes()
    header = b"!<arch>\\nbridge.o/       0           0     0     644     "
    size = f"{len(contents):<10}".encode("ascii")
    return header + size + b"`\\n" + contents + b"\\n" * (len(contents) % 2)

source = Path("compiler/backend/llvm/bridge/emit.cpp")
assert source.is_file()
assert Path("runtime/native/hotpatch_reloc_core.h").is_file()
checkout = Path(__file__).resolve().parent
live_source = checkout / source
output, flag = sys.argv[1:]
with (checkout / "compiler.log").open("a", encoding="utf-8") as log:
    log.write(flag + "\\n")
print("fake compiler ran")
mode_path = checkout / "compiler-mode"
mode = mode_path.read_text() if mode_path.exists() else ""
if mode == "missing-output":
    sys.exit(0)
if mode == "fail":
    Path(output).write_bytes(b"partial artifact")
    sys.exit(7)
if mode == "thin":
    Path(output).with_name("bridge.o").write_bytes(b"fake LLVM bridge artifact\\n")
    Path(output).write_bytes(thin_archive)
    sys.exit(0)
if mode == "provided-archive":
    Path(output).write_bytes((checkout / "provided.a").read_bytes())
    sys.exit(0)
if mode == "source-content":
    Path(output).write_bytes(archive_source(source))
elif mode == "edit-and-restore":
    original = live_source.read_bytes()
    live_source.write_text("int emit() { return 2; }\\n")
    try:
        Path(output).write_bytes(archive_source(source))
    finally:
        live_source.write_bytes(original)
else:
    Path(output).write_bytes(archive)
if mode == "change-source":
    live_source.write_text("int emit() { return 3; }\\n")
if mode == "wait":
    (checkout / "compiler-ready").touch()
    deadline = time.monotonic() + 10
    while not (checkout / "release-compiler").exists():
        if time.monotonic() >= deadline:
            sys.exit("timed out waiting for the test")
        time.sleep(0.01)
"""


class BridgeCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="bridge cache test ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "checkout"
        (self.root / HEADER).parent.mkdir(parents=True)
        (self.root / HEADER).write_text("#define KEEL_LLVM_BRIDGE_ABI_VERSION 1\n")
        (self.root / SOURCE).write_text("int emit() { return 1; }\n")
        (self.root / RELOCATOR).parent.mkdir(parents=True)
        (self.root / RELOCATOR).write_text("/* shared relocator */\n")
        (self.root / "fake compiler.py").write_text(FAKE_COMPILER)
        self.cache = self.root / ".cache/bridge"
        self.output = self.root / "build/lib bridge.a"
        self.command = [
            sys.executable, "-B", str(self.root / "fake compiler.py"), "{output}", "-DVALUE=a b;*",
        ]
        self.toolchain = {"cxx": "fake 1", "llvm": "fake LLVM 23", "lld": "fake LLD 23"}
        self.build_options = {"flags": ["-O2", "-DNDEBUG"]}
        self.target = "arm64-apple-darwin"

    def configuration_args(self, *, target=None, toolchain=None, build_options=None):
        return [
            "--target", target if target is not None else self.target,
            "--toolchain", json.dumps(toolchain if toolchain is not None else self.toolchain),
            "--build-options", json.dumps(
                build_options if build_options is not None else self.build_options
            ),
        ]

    def build(self, *, output=None, command=None, **changes):
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "build_llvm_bridge_cache.py"),
                "--root", str(self.root), "--cache-dir", str(self.cache),
                "--output", str(output or self.output),
                *self.configuration_args(**changes),
                "--command", json.dumps(command if command is not None else self.command),
            ],
            text=True, capture_output=True, check=False, timeout=20,
        )

    def key(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"^[0-9a-f]{64}\n$")
        return result.stdout.strip()

    def calls(self):
        log = self.root / "compiler.log"
        return log.read_text().splitlines() if log.exists() else []

    def assert_failed(self, result, diagnostic):
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(diagnostic, result.stderr)

    def test_miss_publishes_verified_entry_and_hit_uses_zero_compiler_calls(self):
        result = self.build()
        key = self.key(result)
        self.assertIn("fake compiler ran", result.stderr)
        entry = self.cache / key
        self.assertEqual((entry / "artifact").read_bytes(), ARTIFACT)
        metadata = json.loads((entry / "metadata.json").read_text())
        self.assertEqual(metadata["key"], key)
        self.assertEqual(metadata["sha256"], hashlib.sha256(ARTIFACT).hexdigest())
        self.assertEqual(self.output.read_bytes(), ARTIFACT)

        expected = subprocess.check_output([
            sys.executable, "-B", str(SCRIPTS / "check_cpp_loc_guard.py"),
            "--root", str(self.root), "cache-key",
            *self.configuration_args(build_options={
                "command": self.command, "options": self.build_options,
            }),
        ], text=True, timeout=10).strip()
        self.assertEqual(key, expected)

        (self.root / "fake compiler.py").unlink()
        restored = self.output.with_name("restored.a")
        self.assertEqual(self.key(self.build(output=restored)), key)
        self.assertEqual(restored.read_bytes(), ARTIFACT)
        self.assertEqual(self.calls(), ["-DVALUE=a b;*"])

    def test_bridge_inputs_and_configuration_invalidate_the_cache(self):
        keys = {self.key(self.build())}
        for changes in (
            {"target": "x86_64-unknown-linux-gnu"},
            {"toolchain": self.toolchain | {"llvm": "fake LLVM 24"}},
            {"build_options": {"flags": ["-DNDEBUG", "-O2"]}},
        ):
            with self.subTest(changes=changes):
                key = self.key(self.build(**changes))
                self.assertNotIn(key, keys)
                keys.add(key)
        for file, contents in (
            (SOURCE, "int emit() { return 2; }\n"),
            (HEADER, "#define KEEL_LLVM_BRIDGE_ABI_VERSION 2\n"),
            (RELOCATOR, "/* updated relocator */\n"),
        ):
            with self.subTest(file=file):
                path = self.root / file
                original = path.read_bytes()
                path.write_text(contents)
                key = self.key(self.build())
                path.write_bytes(original)
                self.assertNotIn(key, keys)
                keys.add(key)
        self.assertEqual(len(self.calls()), 7)

    def test_macho_stack_source_invalidates_the_cache(self):
        source = self.root / SOURCE.with_name("macho_stack.c")
        source.write_text("int stack = 0;\n")
        original = self.key(self.build())
        source.write_text("int stack = 33554432;\n")
        self.assertNotEqual(original, self.key(self.build()))

    def test_compiler_command_changes_invalidate_the_cache(self):
        original = self.key(self.build())
        changed = self.command[:-1] + ["-DVALUE=changed"]
        self.assertNotEqual(self.key(self.build(command=changed)), original)
        self.assertEqual(self.calls(), [self.command[-1], changed[-1]])

    def test_failed_or_missing_artifact_does_not_publish_and_can_retry(self):
        mode = self.root / "compiler-mode"
        mode.write_text("fail")
        self.assert_failed(self.build(), "returned non-zero exit status 7")
        self.assertFalse(self.output.exists())
        self.assertFalse(any(path.is_dir() for path in self.cache.iterdir()))

        self.output.parent.mkdir()
        self.output.write_bytes(b"previous output")
        mode.write_text("missing-output")
        self.assert_failed(self.build(), "artifact")
        self.assertEqual(self.output.read_bytes(), b"previous output")
        self.assertFalse(any(path.is_dir() for path in self.cache.iterdir()))

        mode.unlink()
        self.key(self.build())
        self.assertEqual(self.output.read_bytes(), ARTIFACT)
        self.assertEqual(len(self.calls()), 3)

    def test_source_change_during_compile_does_not_publish(self):
        (self.root / "compiler-mode").write_text("change-source")
        self.assert_failed(self.build(), "bridge inputs changed during compilation")
        self.assertFalse(self.output.exists())
        self.assertFalse(any(path.is_dir() for path in self.cache.iterdir()))

    def test_thin_archive_does_not_publish_or_replace_output(self):
        (self.root / "compiler-mode").write_text("thin")
        self.output.parent.mkdir()
        self.output.write_bytes(b"previous output")

        self.assert_failed(self.build(), "expected a self-contained ar archive")
        self.assertFalse(any(path.is_dir() for path in self.cache.iterdir()))
        self.assertEqual(self.output.read_bytes(), b"previous output")
        self.assertEqual(len(self.calls()), 1)

    def test_cached_thin_archive_fails_even_with_matching_digest(self):
        entry = self.cache / self.key(self.build())
        (entry / "artifact").write_bytes(THIN_ARCHIVE)
        metadata_path = entry / "metadata.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["sha256"] = hashlib.sha256(THIN_ARCHIVE).hexdigest()
        metadata_path.write_text(json.dumps(metadata))

        self.assert_failed(self.build(), "expected a self-contained ar archive")
        self.assertEqual(self.output.read_bytes(), ARTIFACT)
        self.assertEqual(len(self.calls()), 1)

    def test_malformed_archive_does_not_publish_and_can_retry(self):
        (self.root / "compiler-mode").write_text("provided-archive")
        self.output.parent.mkdir()
        self.output.write_bytes(b"previous output")
        supplied = self.root / "provided.a"
        for archive, diagnostic in MALFORMED_ARCHIVES:
            with self.subTest(archive=archive):
                supplied.write_bytes(archive)
                self.assert_failed(self.build(), diagnostic)
                self.assertFalse(any(path.is_dir() for path in self.cache.iterdir()))
                self.assertEqual(self.output.read_bytes(), b"previous output")

        valid_archive = ODD_ARCHIVE + ARTIFACT[8:]
        supplied.write_bytes(valid_archive)
        self.key(self.build())
        self.assertEqual(self.output.read_bytes(), valid_archive)
        self.assertEqual(len(self.calls()), len(MALFORMED_ARCHIVES) + 1)

    def test_cached_malformed_archive_fails_even_with_matching_digest(self):
        entry = self.cache / self.key(self.build())
        metadata_path = entry / "metadata.json"
        metadata = json.loads(metadata_path.read_text())
        for archive, diagnostic in MALFORMED_ARCHIVES:
            with self.subTest(archive=archive):
                (entry / "artifact").write_bytes(archive)
                metadata["sha256"] = hashlib.sha256(archive).hexdigest()
                metadata_path.write_text(json.dumps(metadata))
                self.assert_failed(self.build(), diagnostic)
                self.assertEqual(self.output.read_bytes(), ARTIFACT)
        self.assertEqual(len(self.calls()), 1)

    def test_transient_source_edit_cannot_poison_cache(self):
        original = (self.root / SOURCE).read_bytes()
        (self.root / "compiler-mode").write_text("edit-and-restore")

        key = self.key(self.build())
        self.assertEqual((self.root / SOURCE).read_bytes(), original)
        archive = (self.cache / key / "artifact").read_bytes()
        self.assertIn(original, archive)
        self.assertEqual(self.output.read_bytes(), archive)

        self.output.unlink()
        self.assertEqual(self.key(self.build()), key)
        self.assertEqual(self.output.read_bytes(), archive)
        self.assertEqual(self.calls(), [self.command[-1]])

    def test_source_change_while_acquiring_lock_rejects_stale_cache_hit(self):
        with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            import build_llvm_bridge_cache as bridge_cache

        key = self.key(self.build())
        self.output.write_bytes(b"previous output")
        flock = bridge_cache.fcntl.flock

        def change_source_before_lock_acquisition(lock, operation):
            self.assertEqual(Path(lock.name), self.cache / f"{key}.lock")
            (self.root / SOURCE).write_text("int emit() { return 2; }\n")
            flock(lock, operation)

        with patch.object(bridge_cache.fcntl, "flock", change_source_before_lock_acquisition):
            with self.assertRaisesRegex(ValueError, "bridge inputs changed while acquiring cache lock"):
                bridge_cache.build_or_restore(
                    self.root, self.cache, self.output, target=self.target,
                    toolchain=self.toolchain, build_options=self.build_options,
                    command=self.command,
                )

        self.assertEqual(self.output.read_bytes(), b"previous output")
        self.assertEqual(self.calls(), [self.command[-1]])

    def test_stale_restore_cannot_replace_newer_output(self):
        with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            import build_llvm_bridge_cache as bridge_cache

        (self.root / "compiler-mode").write_text("source-content")
        original_key = self.key(self.build())
        newer_source = b"int emit() { return 2; }\n"
        newer_archive = None
        artifact_digest = bridge_cache.artifact_digest
        bridge_cache_key = bridge_cache.bridge_cache_key

        def install_newer_output_after_copy(artifact, destination):
            nonlocal newer_archive
            digest = artifact_digest(artifact, destination)
            self.assertEqual(artifact, self.cache / original_key / "artifact")
            (self.root / SOURCE).write_bytes(newer_source)
            self.assertNotEqual(self.key(self.build()), original_key)
            newer_archive = self.output.read_bytes()
            self.assertIn(newer_source, newer_archive)
            return digest

        def check_key_under_output_lock(root, **configuration):
            if root == self.root and (root / SOURCE).read_bytes() == newer_source:
                lock_path = self.output.parent / ".llvm-bridge-locks" / self.output.name
                with lock_path.open("a") as contender:
                    with self.assertRaises(BlockingIOError):
                        bridge_cache.fcntl.flock(
                            contender, bridge_cache.fcntl.LOCK_EX | bridge_cache.fcntl.LOCK_NB,
                        )
            return bridge_cache_key(root, **configuration)

        with (
            patch.object(bridge_cache, "artifact_digest", install_newer_output_after_copy),
            patch.object(bridge_cache, "bridge_cache_key", check_key_under_output_lock),
        ):
            with self.assertRaisesRegex(ValueError, "bridge inputs changed before installation"):
                bridge_cache.build_or_restore(
                    self.root, self.cache, self.output, target=self.target,
                    toolchain=self.toolchain, build_options=self.build_options,
                    command=self.command,
                )

        self.assertEqual(self.output.read_bytes(), newer_archive)
        self.assertEqual(self.calls(), [self.command[-1]] * 2)

    def test_output_cannot_replace_a_lock_or_use_a_reserved_path(self):
        self.key(self.build())
        locks = self.output.parent / ".llvm-bridge-locks"
        lock_path = locks / self.output.name
        alias = self.output.parent / "alias"
        alias.symlink_to(locks, target_is_directory=True)
        with lock_path.open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            inode = lock_path.stat().st_ino
            for output in (
                lock_path,
                alias / lock_path.name,
                locks / "nested" / "result.a",
                locks.with_name(".LLVM-BRIDGE-LOCKS") / lock_path.name,
                locks,
            ):
                with self.subTest(output=output):
                    self.assert_failed(
                        self.build(output=output, target="x86_64-unknown-linux-gnu"),
                        "reserved .llvm-bridge-locks",
                    )
            self.assertEqual(lock_path.stat().st_ino, inode)
        self.assertEqual(self.calls(), [self.command[-1]])

    def test_output_lock_directory_cannot_point_outside_reserved_path(self):
        self.key(self.build())
        directory = self.output.parent / "other"
        directory.mkdir()
        (directory / ".llvm-bridge-locks").symlink_to(self.output.parent, target_is_directory=True)
        output = directory / "result.a"
        self.assert_failed(self.build(output=output), "output lock directory must not be a symbolic link")
        self.assertFalse(output.exists())
        self.assertFalse((self.output.parent / output.name).exists())
        self.assertEqual(self.calls(), [self.command[-1]])

    def test_corrupt_entries_fail_without_compiling_or_replacing_output(self):
        entry = self.cache / self.key(self.build())
        metadata_path = entry / "metadata.json"
        metadata = json.loads(metadata_path.read_text())
        artifact_path = entry / "artifact"
        self.output.write_bytes(b"previous output")
        for path, replacement, diagnostic in (
            (artifact_path, ARTIFACT.replace(b"fake", b"junk"), "SHA-256 mismatch"),
            (artifact_path, None, "artifact"),
            (metadata_path, b"{", "invalid bridge cache metadata"),
            (metadata_path, None, "invalid bridge cache metadata"),
            (metadata_path, json.dumps(metadata | {"key": "0" * 64}).encode(), "cache key"),
            (metadata_path, json.dumps(metadata | {"schema": "unknown"}).encode(), "schema"),
            (metadata_path, json.dumps(metadata | {"sha256": "0" * 64}).encode(), "SHA-256 mismatch"),
        ):
            with self.subTest(path=path.name, replacement=replacement):
                original = path.read_bytes()
                if replacement is None:
                    path.unlink()
                else:
                    path.write_bytes(replacement)
                self.assert_failed(self.build(), diagnostic)
                self.assertEqual(self.output.read_bytes(), b"previous output")
                path.write_bytes(original)
        self.assertEqual(len(self.calls()), 1)

    def test_concurrent_requests_publish_only_one_complete_entry(self):
        (self.root / "compiler-mode").write_text("wait")
        with ThreadPoolExecutor(max_workers=5) as pool:
            first = pool.submit(self.build)
            try:
                deadline = time.monotonic() + 10
                while not (self.root / "compiler-ready").exists():
                    self.assertLess(time.monotonic(), deadline, "compiler did not start")
                    time.sleep(0.01)
                self.assertFalse(self.output.exists())
                self.assertFalse(any(
                    path.is_dir() and not path.name.startswith(".") for path in self.cache.iterdir()
                ))
                outputs = [self.output.with_name(f"result-{i}.a") for i in range(4)]
                waiters = [pool.submit(self.build, output=output) for output in outputs]
            finally:
                (self.root / "release-compiler").touch()
            key = self.key(first.result())
            self.assertEqual([self.key(waiter.result()) for waiter in waiters], [key] * 4)

        self.assertEqual(self.calls(), [self.command[-1]])
        self.assertEqual([path.name for path in self.cache.iterdir() if path.is_dir()], [key])
        for output in [self.output, *outputs]:
            self.assertEqual(output.read_bytes(), ARTIFACT)


if __name__ == "__main__":
    unittest.main()
