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
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
ARCH = platform.machine().lower()
NATIVE_CHANGE_TIME = (
    (sys.platform == "darwin" and ARCH == "arm64")
    or (sys.platform.startswith("linux") and ARCH in {"x86_64", "aarch64"})
    or os.name == "nt"
)


@unittest.skipUnless(NATIVE_CHANGE_TIME, "requires a native compiler file stamp")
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
            KEEL_CACHE_ACCEL="1",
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
        for name in ("KOVA_CACHE_DIR", "KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR"):
            self.env.pop(name, None)
        response = COMPILER.with_name("keel_backend_libs.rsp")
        if response.is_file():
            self.env["KEEL_BACKEND_RSP"] = str(response)

    def build(self, name, cache, *, hit, compiler=COMPILER, extra=()):
        project = self.root / name
        project.mkdir()
        source = project / "hello.kova"
        source.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        output = project / ("hello.exe" if os.name == "nt" else "hello")
        result = subprocess.run(
            [compiler, "build", source.name, "-o", output, "-O0", *extra],
            cwd=project, env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(output.is_file())
        prefix = "[cache-trace] "
        traces = [json.loads(line[len(prefix):]) for line in result.stderr.splitlines()
                  if line.startswith(prefix)]
        digest_traces = [trace for trace in traces if trace["layer"] == "compiler-digest"]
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


if __name__ == "__main__":
    unittest.main()
