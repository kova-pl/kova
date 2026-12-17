"""End-to-end tests for LLVM 23 ORC JITLink fast execution (`kova run` & `kova test`)."""

from __future__ import annotations

import os
import platform
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _compiler_bin() -> Path:
    configured = os.environ.get("KOVA_BIN", "")
    if configured:
        return Path(configured).resolve(strict=True)
    for candidate in (ROOT / "build-iter" / "kova", ROOT / "build" / "kova"):
        if candidate.is_file():
            return candidate.resolve(strict=True)
    raise RuntimeError("KOVA_BIN is not set and no build-iter/kova or build/kova binary found")


def _jit_supported() -> bool:
    return platform.system() == "Darwin"


class OrcJitRunTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.cache = self.tmp_path / "cache"
        self.compiler = _compiler_bin()

    def run_kova(self, args: list[str], cwd: Path | None = None, extra_env: dict[str, str] | None = None):
        env = os.environ.copy()
        env["KEEL_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        env["KEEL_GLOBAL_CACHE_DIR"] = str(self.cache)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(self.compiler), *args],
            cwd=str(cwd or self.tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_hello_and_fallback_parity(self):
        jit = self.run_kova(
            ["run", str(ROOT / "examples" / "hello.kova")],
            extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"},
        )
        self.assertEqual(jit.returncode, 0, jit.stderr)
        self.assertEqual(jit.stdout, "Hello, World!\n")
        if _jit_supported():
            self.assertIn("kova jit-run ok ", jit.stderr)

        lld = self.run_kova(
            ["run", str(ROOT / "examples" / "hello.kova")],
            extra_env={"KEEL_JIT_RUN": "0", "KEEL_JIT_RUN_TRACE": "1"},
        )
        self.assertEqual(lld.returncode, 0, lld.stderr)
        self.assertEqual(lld.stdout, jit.stdout)
        self.assertNotIn("kova jit-run ", lld.stderr)

    def test_exit_codes_and_direct_exit_isolation(self):
        ret_prog = self.tmp_path / "ret_code.kova"
        ret_prog.write_text("fn main() -> i64 { return 42 }\n", encoding="utf-8")

        exit_prog = self.tmp_path / "direct_exit.kova"
        exit_prog.write_text(
            'extern "C" fn exit(code: i32)\n'
            'fn main() -> i64 {\n'
            '    println("before-exit")\n'
            '    unsafe { exit(19) }\n'
            '    println("unreachable")\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )

        for src, expected_rc, expected_out in [
            (ret_prog, 42, ""),
            (exit_prog, 19, "before-exit\n"),
        ]:
            jit = self.run_kova(
                ["run", str(src)],
                extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"},
            )
            lld = self.run_kova(["run", str(src)], extra_env={"KEEL_JIT_RUN": "0"})
            self.assertEqual(jit.returncode, expected_rc, jit.stderr)
            self.assertEqual(lld.returncode, expected_rc, lld.stderr)
            self.assertEqual(jit.stdout, expected_out)
            self.assertEqual(lld.stdout, expected_out)
            if _jit_supported():
                self.assertIn("kova jit-run ok ", jit.stderr)
                self.assertIn(f"exit={expected_rc}", jit.stderr)

    def test_cli_args_and_stdio_separation(self):
        prog = self.tmp_path / "args_stdio.kova"
        prog.write_text(
            'extern "C" fn keel_argc() -> i64\n'
            'extern "C" fn keel_argv(i: i64) -> String\n'
            'extern "C" fn keel_eprintln(s: String)\n'
            'fn main() -> i64 {\n'
            '    let n = unsafe { keel_argc() }\n'
            '    println(f"argc={n}")\n'
            '    let mut i: i64 = 1\n'
            '    while i < n {\n'
            '        let a = unsafe { keel_argv(i) }\n'
            '        println(f"arg[{i}]=[{a}]")\n'
            '        i += 1\n'
            '    }\n'
            '    unsafe { keel_eprintln("stderr-marker") }\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )

        cmd = ["run", str(prog), "--", "alpha", "beta gamma", "", "delta"]
        jit = self.run_kova(cmd, extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"})
        lld = self.run_kova(cmd, extra_env={"KEEL_JIT_RUN": "0"})
        self.assertEqual(jit.returncode, 0, jit.stderr)
        self.assertEqual(lld.returncode, 0, lld.stderr)
        expected_stdout = "argc=5\narg[1]=[alpha]\narg[2]=[beta gamma]\narg[3]=[]\narg[4]=[delta]\n"
        self.assertEqual(jit.stdout, expected_stdout)
        self.assertEqual(lld.stdout, expected_stdout)
        self.assertIn("stderr-marker\n", jit.stderr)
        self.assertIn("stderr-marker\n", lld.stderr)
        if _jit_supported():
            self.assertIn("kova jit-run ok ", jit.stderr)

    def test_multi_module_cgus_and_kpir_replay(self):
        proj = self.tmp_path / "multi_mod"
        proj.mkdir()
        (proj / "kova.toml").write_text(
            '[package]\nname = "multi_mod"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        src = proj / "src"
        src.mkdir()
        (src / "helper.kova").write_text(
            "package multi_mod\n"
            "pub fn compute(x: i64) -> i64 { return x * 3 + 7 }\n",
            encoding="utf-8",
        )
        (src / "main.kova").write_text(
            "package multi_mod\n"
            "import helper.{compute}\n"
            'fn main() -> i64 {\n'
            '    println(f"sum={compute(10)}")\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )

        for _ in range(2):
            jit = self.run_kova(
                ["run", str(src / "main.kova")],
                cwd=proj,
                extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1", "KOVA_KPIR_REPLAY": "1"},
            )
            self.assertEqual(jit.returncode, 0, jit.stderr)
            self.assertEqual(jit.stdout, "sum=37\n")
            if _jit_supported():
                self.assertIn("kova jit-run ok ", jit.stderr)

    def test_kova_test_pass_and_fail(self):
        passing = self.tmp_path / "pass_test.kova"
        passing.write_text(
            "@test\n"
            "fn test_math() {\n"
            "    assert_eq(2 + 2, 4)\n"
            "}\n"
            "@test\n"
            "fn test_mul() {\n"
            "    assert_eq(6 * 7, 42)\n"
            "}\n",
            encoding="utf-8",
        )
        failing = self.tmp_path / "fail_test.kova"
        failing.write_text(
            "@test\n"
            "fn test_broken() {\n"
            "    assert_eq(1 + 1, 3)\n"
            "}\n",
            encoding="utf-8",
        )

        jit_pass = self.run_kova(["test", str(passing)], extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"})
        lld_pass = self.run_kova(["test", str(passing)], extra_env={"KEEL_JIT_RUN": "0"})
        self.assertEqual(jit_pass.returncode, 0, jit_pass.stderr)
        self.assertEqual(lld_pass.returncode, 0, lld_pass.stderr)
        self.assertEqual(jit_pass.stdout, lld_pass.stdout)
        if _jit_supported():
            self.assertIn("kova jit-run ok ", jit_pass.stderr)

        jit_fail = self.run_kova(["test", str(failing)], extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"})
        lld_fail = self.run_kova(["test", str(failing)], extra_env={"KEEL_JIT_RUN": "0"})
        self.assertNotEqual(jit_fail.returncode, 0)
        self.assertEqual(jit_fail.returncode, lld_fail.returncode)
        if _jit_supported():
            self.assertIn("kova jit-run ok ", jit_fail.stderr)

    def test_signal_isolation(self):
        prog = self.tmp_path / "abort_prog.kova"
        prog.write_text(
            'extern "C" fn abort()\n'
            "fn main() -> i64 {\n"
            "    unsafe { abort() }\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        jit = self.run_kova(["run", str(prog)], extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"})
        lld = self.run_kova(["run", str(prog)], extra_env={"KEEL_JIT_RUN": "0"})
        self.assertEqual(jit.returncode, lld.returncode)
        self.assertGreater(jit.returncode, 128)
        if _jit_supported():
            self.assertIn("kova jit-run ok ", jit.stderr)

    def test_fallback_for_ineligible_options_and_tls(self):
        hello = str(ROOT / "examples" / "hello.kova")

        opt2 = self.run_kova(["run", hello, "--opt=2"], extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"})
        self.assertEqual(opt2.returncode, 0, opt2.stderr)
        self.assertEqual(opt2.stdout, "Hello, World!\n")
        self.assertNotIn("kova jit-run ", opt2.stderr)

        kept_obj = self.tmp_path / "kept.o"
        keep = self.run_kova(
            ["run", hello, f"--keep-obj={kept_obj}"],
            extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"},
        )
        self.assertEqual(keep.returncode, 0, keep.stderr)
        self.assertEqual(keep.stdout, "Hello, World!\n")
        self.assertTrue(kept_obj.is_file())
        self.assertNotIn("kova jit-run ", keep.stderr)

        # --sanitize=mem must bypass JIT and run via lld.
        san = self.run_kova(
            ["run", hello, "--sanitize=mem"],
            extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"},
        )
        self.assertEqual(san.returncode, 0, san.stderr)
        self.assertEqual(san.stdout, "Hello, World!\n")
        self.assertNotIn("kova jit-run ", san.stderr)

        tls_prog = self.tmp_path / "tls.kova"
        tls_prog.write_text(
            "package runtime.orc_jit_tls\n"
            "@thread_local\n"
            "let mut cell: i64 = 0\n"
            "@no_suspend\n"
            "fn bump() -> i64 {\n"
            "    cell = cell + 16\n"
            "    return cell\n"
            "}\n"
            "fn main() -> i64 {\n"
            '    println(f"tls={bump()}")\n'
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        tls_res = self.run_kova(["run", str(tls_prog)], extra_env={"KEEL_JIT_RUN": "1", "KEEL_JIT_RUN_TRACE": "1"})
        self.assertEqual(tls_res.returncode, 0, tls_res.stderr)
        self.assertEqual(tls_res.stdout, "tls=16\n")
        self.assertIn("kova jit-run fallback reason=thread-local", tls_res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
