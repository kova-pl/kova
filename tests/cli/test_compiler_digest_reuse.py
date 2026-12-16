"""CLI regressions for the shared compiler executable fingerprint."""

import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"))).resolve()
ARCH = platform.machine().lower()
RUNNING_IMAGE_IDENTITY = (
    sys.platform in {"darwin", "win32"}
    or (sys.platform.startswith("linux") and ARCH in {"x86_64", "aarch64"})
)


@unittest.skipUnless(RUNNING_IMAGE_IDENTITY, "requires running compiler image identity")
class CompilerDigestReuseTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(COMPILER.is_file(), f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        directory = tempfile.TemporaryDirectory(prefix="kova-compiler-digest-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        home = self.root / "home"
        home.mkdir()
        self.default_cache = home / ".cache" / "kova"
        self.env = dict(
            os.environ,
            HOME=str(home),
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_DEBUG_FRONTEND="1",
            KEEL_FRONTEND_CACHE="0",
            KEEL_CGU_CACHE="1",
            KEEL_CGU_COUNT="",
            KEEL_NOOP_FASTPATH="0",
            KEEL_NO_CACHE="0",
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
            KOVA_CACHE_TRACE="1",
            KEEL_LOCAL_CACHE_DIR="",
            KOVA_LOCAL_CACHE_DIR="",
        )
        for name in ("KEEL_CACHE_ACCEL", "KOVA_CACHE_DIR", "KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR"):
            self.env.pop(name, None)
        if os.name == "nt":
            # A copied compiler still needs the original installation's DLLs.
            self.env["PATH"] = str(COMPILER.parent) + os.pathsep + self.env["PATH"]
        response = COMPILER.with_name("keel_backend_libs.rsp")
        if response.is_file():
            self.env["KEEL_BACKEND_RSP"] = str(response)

    def build(self, name, cache, *, hit, compiler=COMPILER, extra=(), env=None):
        project = self.root / name
        project.mkdir()
        source = project / "hello.kova"
        source.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        output = project / ("hello.exe" if os.name == "nt" else "hello")
        result = subprocess.run(
            [compiler, "build", source.name, "-o", output, "-O0", *extra],
            cwd=project, env=self.env if env is None else env, capture_output=True,
            text=True, timeout=270,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(output.is_file())
        self.assertEqual(result.stderr.count("hashing compiler executable"),
                         int(hit is False), result.stderr)
        prefix = "[cache-trace] "
        traces = [json.loads(line[len(prefix):]) for line in result.stderr.splitlines()
                  if line.startswith(prefix)]
        digest_traces = [trace for trace in traces if trace["layer"] == "compiler-digest"]
        if hit is None:
            self.assertEqual(digest_traces, [], result.stderr)
            return None
        self.assertEqual(len(digest_traces), 1, result.stderr)
        trace, = digest_traces
        self.assertEqual(Path(trace["cache_root"]).resolve(), cache)
        self.assertEqual((trace["hits"], trace["misses"]), (1, 0) if hit else (0, 1))
        key = trace["key"]
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        return cache / "compiler-digests" / key[:2] / f"{key}.ref"

    def test_shared_digest_reused_across_cold_projects(self):
        with COMPILER.open("rb") as executable:
            expected = hashlib.file_digest(executable, "sha256").hexdigest()
        for name, variable, cache in (
            ("default", None, self.default_cache),
            ("global", "KEEL_GLOBAL_CACHE_DIR", self.root / "global"),
        ):
            with self.subTest(root=name):
                if variable:
                    self.env[variable] = str(cache)
                memo = self.build(f"{name}-first", cache, hit=False)
                self.assertEqual(memo.read_text(encoding="ascii"), expected)
                before = memo.stat()
                self.assertEqual(self.build(f"{name}-second", cache, hit=True), memo)
                after = memo.stat()
                self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_no_cache_skips_executable_read(self):
        self.env["KEEL_NO_CACHE"] = "1"
        self.build("disabled", self.default_cache, hit=None)
        self.assertFalse((self.default_cache / "compiler-digests").exists())

    def test_corrupt_refs_are_recomputed_and_repaired(self):
        cache = self.default_cache
        memo = self.build("prime", cache, hit=False)
        expected = memo.read_bytes()
        for i, bad in enumerate((expected[:13], b"x" * 64, b"0" * 64)):
            with self.subTest(bad=bad):
                memo.write_bytes(bad)
                self.assertEqual(self.build(f"repair-{i}", cache, hit=False), memo)
                self.assertEqual(memo.read_bytes(), expected)
                self.assertEqual(self.build(f"reuse-{i}", cache, hit=True), memo)

    def test_explicit_cache_roots_isolate_digest_lookups(self):
        default = self.build("default", self.default_cache, hit=False)
        isolated = self.root / "isolated"
        isolated.mkdir()
        self.env["KOVA_CACHE_DIR"] = str(isolated)
        memo = self.build("isolated-first", isolated, hit=False)
        self.assertEqual(memo.name, default.name)
        self.assertEqual(self.build("isolated-second", isolated, hit=True), memo)
        explicit = self.root / "explicit"
        explicit.mkdir()
        self.build("explicit-first", explicit, hit=False, extra=(f"--global-cache-dir={explicit}",))

    def test_mtime_and_compiler_replacement_invalidate_digest(self):
        cache = self.root / "global"
        self.env["KEEL_GLOBAL_CACHE_DIR"] = str(cache)
        compiler = self.root / COMPILER.name
        shutil.copy2(COMPILER, compiler)
        original = self.build("original", cache, hit=False, compiler=compiler)
        before = compiler.stat()
        os.utime(compiler, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        touched = self.build("touched", cache, hit=False, compiler=compiler)
        self.assertNotEqual(touched, original)

        replacement = self.root / f"replacement-{compiler.name}"
        shutil.copy2(compiler, replacement)
        before = compiler.stat()
        replacement.replace(compiler)
        after = compiler.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        self.assertNotEqual((after.st_ino, after.st_ctime_ns), (before.st_ino, before.st_ctime_ns))
        replaced = self.build("replaced", cache, hit=False, compiler=compiler)
        self.assertNotEqual(replaced, touched)
        self.assertEqual(replaced.read_bytes(), original.read_bytes())
        self.assertEqual(self.build("replacement-hit", cache, hit=True, compiler=compiler), replaced)

    @unittest.skipIf(os.name == "nt", "requires cc and ar")
    def test_link_inputs_invalidate_on_touch_and_replacement(self):
        self.env["KEEL_GLOBAL_CACHE_DIR"] = str(self.root / "global")
        source = self.root / "main.kova"
        source.write_text('extern "C" fn value() -> i64\n'
                          'fn main() -> i64 { return unsafe { value() } }\n')
        output = self.root / "program"
        obj = self.root / "value.o"
        archive = self.root / "libvalue.a"

        def compile_input(path, value):
            subprocess.run(["cc", "-x", "c", "-", "-c", "-o", obj],
                           input=f"long long value(void) {{ return {value}; }}",
                           text=True, check=True, capture_output=True, timeout=270)
            if path == archive:
                subprocess.run(["ar", "rcs", archive, obj], check=True,
                               capture_output=True, timeout=270)

        def link(path, expected, hit):
            result = subprocess.run(
                [COMPILER, "build", source, "-O0", f"--link-lib={path}", "-o", output],
                cwd=self.root, env=self.env, capture_output=True, text=True, timeout=270,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual("[link-cache] closed link action hit" in result.stderr, hit, result.stderr)
            self.assertEqual(subprocess.run([output], timeout=270).returncode, expected)

        for path in (obj, archive):
            with self.subTest(path=path):
                compile_input(path, 11)
                link(path, 11, False)
                link(path, 11, True)
                before = path.stat()
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns - 2_000_000_000))
                link(path, 11, False)
                link(path, 11, True)
                touched = path.stat()
                compile_input(path, 22)
                os.utime(path, ns=(touched.st_atime_ns, touched.st_mtime_ns))
                link(path, 22, False)
                link(path, 22, True)

    def project(self, native=False):
        project = self.root / "project"
        (project / "src").mkdir(parents=True)
        (project / "mod.kova").write_text(
            'Mod {name: "digest", version: "0.1.0", paths: ["src", "native", "mod.kova"]}\n')
        source = "package digest\n"
        if native:
            (project / "native").mkdir()
            (project / "native/value.c").write_text("long long value(void) { return 11; }\n")
            source += ('extern "C" fn value() -> i64\n'
                       '@io\npub fn main() -> i64 { return unsafe { value() } }\n')
        else:
            source += "pub fn main() -> i64 { return 0 }\n"
        (project / "src/main.kova").write_text(source)
        self.env.update(KEEL_GLOBAL_CACHE_DIR=str(self.default_cache),
                        KEEL_FRONTEND_CACHE="1", KEEL_CACHE_ACCEL="1")
        return project

    def project_build(self, project, *extra, expected=0):
        output = project / ("program.exe" if os.name == "nt" else "program")
        result = subprocess.run(
            [COMPILER, "build", ".", "-O0", "-o", output, "--timings", "--format=json", *extra],
            cwd=project, env=self.env, capture_output=True, text=True, timeout=270)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(subprocess.run([output], timeout=270).returncode, expected)
        return result

    def test_digest_checks_are_bound_to_stamp_keys_and_repaired(self):
        project = self.project()
        self.project_build(project)
        compiler, = self.default_cache.glob("compiler-digests/*/*.ref")
        refs = [compiler]
        # Portable Darwin stamps bypass persistent dependency refs.
        if sys.platform != "darwin" or ARCH == "arm64":
            refs.append(next(self.default_cache.glob("frontend-v1/link-dep-digests/*/*.ref")))
        for ref in refs:
            digest = ref.read_bytes()
            check = ref.with_suffix(".ref.check")
            expected = hashlib.sha256(ref.stem.encode() + digest).hexdigest().encode()
            self.assertEqual(check.read_bytes(), expected)
            for damage in ("missing", "truncated", "mismatched", "hex flip"):
                with self.subTest(slot=ref.parent.parent.name, damage=damage):
                    if damage == "missing":
                        check.unlink()
                    elif damage == "truncated":
                        check.write_bytes(expected[:13])
                    elif damage == "mismatched":
                        check.write_bytes(hashlib.sha256(b"wrong-key" + digest).hexdigest().encode())
                    else:
                        ref.write_bytes(digest[:-1] + (b"1" if digest.endswith(b"0") else b"0"))
                    result = self.project_build(project)
                    self.assertEqual("hashing compiler executable" in result.stderr, ref == compiler)
                    self.assertIn("closed link action hit", result.stderr)
                    self.assertEqual(ref.read_bytes(), digest)
                    self.assertEqual(check.read_bytes(), expected)

    @unittest.skipIf(os.name == "nt", "requires cc and POSIX native object names")
    def test_no_cache_bypasses_warm_native_and_compiler_caches(self):
        project = self.project(native=True)
        self.project_build(project, expected=11)
        local = project / ".kova-cache"
        obj, = (local / "native").glob("*.o")
        # A persistent object hit would now return 99, even with unchanged source.
        subprocess.run(["cc", "-x", "c", "-", "-c", "-o", obj],
                       input="long long value(void) { return 99; }",
                       text=True, check=True, capture_output=True, timeout=270)

        def snapshot():
            return {path: (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    for root in (local, self.default_cache)
                    for path in root.rglob("*") for info in (path.stat(),)}

        before = snapshot()
        temporary = self.root / "tmp"
        temporary.mkdir()
        self.env.update(KEEL_NO_CACHE="1", KEEL_NOOP_FASTPATH="1", TMPDIR=str(temporary))
        result = self.project_build(project, expected=11)
        self.assertNotIn("[cache-trace]", result.stderr)
        self.assertNotIn("hashing compiler executable", result.stderr)
        self.assertEqual(snapshot(), before)
        self.assertFalse(list(temporary.glob("keel-native-*")))
        # A new object key must not be published either.
        (project / "native/value.c").write_text("long long value(void) { return 22; }\n")
        self.project_build(project, expected=22)
        self.assertEqual(snapshot(), before)
        self.assertFalse(list(temporary.glob("keel-native-*")))

    @unittest.skipIf(os.name == "nt", "requires a POSIX worker and dependency file")
    def test_noop_tracks_unused_archive(self):
        project = self.project()
        self.env.update(KEEL_NOOP_FASTPATH="1", KEEL_VERIFY_MIDEND="0", KEEL_BENCH_BUILD="0")
        archive = self.root / "libunused.a"

        # Some LLD versions report even unused archives. Model omission at
        # the worker boundary, after the real linker has produced its output.
        worker = self.root / "worker"
        worker.write_text(f"""#!{sys.executable}
from pathlib import Path
import subprocess
import sys

args = Path(sys.argv[-1]).read_bytes().split(b"\\0")
subprocess.run([{str(COMPILER)!r}, *sys.argv[1:]], check=True, timeout=270)
archive = {os.fsencode(archive)!r}
for i, arg in enumerate(args):
    if arg == b"-dependency_info":
        report = Path(args[i + 1].decode())
        report.write_bytes(report.read_bytes().replace(b"\\x10" + archive + b"\\0", b""))
    elif arg.startswith(b"--dependency-file="):
        report = Path(arg.split(b"=", 1)[1].decode())
        report.write_bytes(report.read_bytes().replace(archive, b""))
""")
        worker.chmod(0o755)
        self.env["KOVA_LLVM_BRIDGE_WORKER_EXE"] = str(worker)

        def replace(value):
            obj = self.root / "unused.o"
            subprocess.run(["cc", "-x", "c", "-", "-c", "-o", obj],
                           input=f"int unused(void) {{ return {value}; }}",
                           text=True, check=True, capture_output=True, timeout=270)
            replacement = self.root / "replacement.a"
            subprocess.run(["ar", "rcs", replacement, obj], check=True,
                           capture_output=True, timeout=270)
            replacement.replace(archive)

        def build(hit):
            result = self.project_build(project, f"--link-lib={archive}")
            timing = json.loads(result.stdout.splitlines()[-1])
            self.assertEqual(bool(timing.get("noop_fastpath")), hit, result.stderr)
            self.assertNotIn("closed link action hit", result.stderr)

        replace(11)
        build(False)
        build(True)
        record, = self.default_cache.glob("link-actions-v2/*/*")
        files = json.loads(record.read_bytes().split(b"\n", 1)[1])["files"]
        self.assertNotIn(str(archive), files)
        before = archive.stat()
        replace(22)
        self.assertEqual(archive.stat().st_size, before.st_size)
        os.utime(archive, ns=(before.st_atime_ns, before.st_mtime_ns))
        build(False)
        build(True)

    @unittest.skipIf(os.name == "nt", "requires a POSIX preload constructor")
    def test_running_image_survives_executable_path_swaps(self):
        # Run the swap after exec has selected the image, before the compiler
        # can inspect its own path. No timing window in the test process.
        source = self.root / "swap.c"
        source.write_text("""
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

__attribute__((constructor)) static void swap_compiler(void) {
    const char *path = getenv("KOVA_TEST_SWAP_PATH");
    if (!path) return;
    if (rename(path, getenv("KOVA_TEST_SWAP_BACKUP")) ||
        rename(getenv("KOVA_TEST_SWAP_REPLACEMENT"), path)) {
        perror("compiler path swap");
        _exit(125);
    }
    unsetenv("KOVA_TEST_SWAP_PATH");
}
""", encoding="ascii")
        macos = sys.platform == "darwin"
        preload = "DYLD_INSERT_LIBRARIES" if macos else "LD_PRELOAD"
        shim = self.root / ("swap.dylib" if macos else "swap.so")
        options = ["-dynamiclib"] if macos else ["-shared", "-fPIC"]
        build_shim = subprocess.run(["cc", *options, source, "-o", shim],
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(build_shim.returncode, 0, build_shim.stderr)
        with COMPILER.open("rb") as executable:
            expected = hashlib.file_digest(executable, "sha256").hexdigest()

        for kind in ("file", "directory"):
            with self.subTest(kind=kind):
                installation = self.root / f"installed-{kind}"
                installation.mkdir()
                compiler = installation / COMPILER.name
                shutil.copy2(COMPILER, compiler)
                replacement_dir = self.root / f"replacement-{kind}"
                replacement_dir.mkdir()
                replacement = replacement_dir / compiler.name
                shutil.copy("/usr/bin/true", replacement)
                with replacement.open("rb") as executable:
                    unrelated = hashlib.file_digest(executable, "sha256").hexdigest()
                self.assertNotEqual(expected, unrelated)

                swapped = installation if kind == "directory" else compiler
                substitute = replacement_dir if kind == "directory" else replacement
                backup = self.root / f"backup-{kind}"
                cache = self.root / f"cache-{kind}"
                env = {
                    **self.env, "KEEL_GLOBAL_CACHE_DIR": str(cache),
                    "KOVA_LLVM_BRIDGE_WORKER_EXE": str(COMPILER), preload: str(shim),
                    "KOVA_TEST_SWAP_PATH": str(swapped), "KOVA_TEST_SWAP_BACKUP": str(backup),
                    "KOVA_TEST_SWAP_REPLACEMENT": str(substitute),
                }
                memo = self.build(f"swapped-{kind}", cache, hit=None if macos else False,
                                  compiler=compiler, env=env)
                self.assertTrue(backup.exists())
                with compiler.open("rb") as executable:
                    self.assertEqual(hashlib.file_digest(executable, "sha256").hexdigest(), unrelated)
                if macos:
                    self.assertFalse(list(cache.glob("compiler-digests/*/*.ref")))
                else:
                    self.assertEqual(memo.read_text(encoding="ascii"), expected)


if __name__ == "__main__":
    unittest.main()
