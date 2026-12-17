"""End-to-end tests, linkage verification, and latency benchmarks for `kova-thin`."""

import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _resolve_kova_thin() -> Path:
    env_val = os.environ.get("KOVA_THIN_BIN", "")
    if env_val:
        return Path(env_val).resolve()
    built = ROOT / "build" / "kova-thin"
    if not built.exists():
        subprocess.run(["bash", str(ROOT / "scripts" / "build_thin_client.sh"), str(built)], check=True)
    return built.resolve()


def _resolve_kova_core() -> Path:
    for key in ("KOVA_CORE_BIN", "KOVA_BIN"):
        val = os.environ.get(key, "")
        if val:
            return Path(val).resolve()
    candidates = [
        ROOT / "build" / "kova-stage3",
        ROOT / "build" / "kova",
        Path("/Users/jihuayu/code/keel-wt-m16-lang/build/kova-stage3"),
    ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve()
    return (ROOT / "build" / "kova").resolve()


KOVA_THIN = _resolve_kova_thin()
KOVA_CORE = _resolve_kova_core()


def _clean_env(cache_dir: Path, include_core_bin: bool = True, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    core_parent = KOVA_CORE.parent
    source_root = core_parent.parent if (core_parent.parent / "std").is_dir() else ROOT
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(source_root),
        KEEL_INSTALLED_ROOT=str(source_root),
        KEEL_STD_DIR=str(source_root / "std"),
        KOVA_STD_DIR=str(source_root / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
    )
    if (core_parent / "keel_backend_libs.rsp").exists():
        env["KEEL_BACKEND_RSP"] = str(core_parent / "keel_backend_libs.rsp")
    if (core_parent / "libkeel_rt.a").exists():
        env["KEEL_RT_LIB"] = str(core_parent / "libkeel_rt.a")
    if include_core_bin:
        env["KOVA_CORE_BIN"] = str(KOVA_CORE)
    env.update(extra)
    return env


@unittest.skipIf(os.name == "nt", "kova-thin POSIX AF_UNIX client tests require POSIX")
class KovaThinClientTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ktc-", dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self._sockets: list[Path] = []
        self.addCleanup(self._stop_all_daemons)

    def _stop_all_daemons(self):
        for sock in self._sockets:
            if sock.exists():
                try:
                    subprocess.run(
                        [KOVA_THIN, "daemon", "stop", "--socket", str(sock)],
                        cwd=self.root,
                        env=_clean_env(self.cache),
                        capture_output=True,
                        timeout=10,
                    )
                except Exception:
                    pass

    def _sock(self, name: str = "d.sock") -> Path:
        path = self.root / name
        self._sockets.append(path)
        return path

    def _make_project(self, name: str, main_body: str, extra_mod: str = "") -> Path:
        proj = self.root / name
        src = proj / "src"
        src.mkdir(parents=True)
        (proj / "mod.kova").write_text(f'Mod {{ name: "{name}", paths: ["src"] }}\n')
        (src / "main.kova").write_text(main_body)
        if extra_mod:
            (src / "helper.kova").write_text(extra_mod)
        return proj

    def test_zero_llvm_linkage(self):
        if sys.platform == "darwin":
            out = subprocess.check_output(["otool", "-L", str(KOVA_THIN)], text=True)
            lines = [ln.strip() for ln in out.splitlines()[1:] if ln.strip()]
            self.assertTrue(lines, f"unexpected empty otool -L output: {out}")
            for ln in lines:
                self.assertNotIn("LLVM", ln, out)
                self.assertNotIn("lld", ln, out)
                self.assertNotIn("libc++", ln, out)
                self.assertTrue(ln.startswith("/usr/lib/libSystem."), f"unexpected dylib: {ln}")
        elif sys.platform.startswith("linux"):
            out = subprocess.check_output(["ldd", str(KOVA_THIN)], text=True)
            self.assertNotIn("libLLVM", out)
            self.assertNotIn("liblld", out)

    def test_digest_and_default_socket_parity(self):
        env = _clean_env(self.cache)
        thin_st = subprocess.run(
            [KOVA_THIN, "daemon", "status", "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
        )
        core_st = subprocess.run(
            [KOVA_CORE, "daemon", "status", "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(thin_st.returncode, 0, thin_st.stderr)
        self.assertEqual(core_st.returncode, 0, core_st.stderr)
        thin_obj = json.loads(thin_st.stdout)
        core_obj = json.loads(core_st.stdout)
        self.assertEqual(thin_obj["compiler_digest"], core_obj["compiler_digest"])
        self.assertEqual(thin_obj["socket"], core_obj["socket"])
        self.assertTrue(Path(str(KOVA_CORE) + ".digest").exists())

    def test_check_build_run_test_and_errors(self):
        sock = self._sock("exec.sock")
        base_env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        strict_env = dict(base_env, KOVA_DAEMON_STRICT="1")

        # Pre-start via kova-thin -> delegates `daemon start` to core.
        start = subprocess.run(
            [KOVA_THIN, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=base_env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)

        proj = self._make_project(
            "app_ok",
            'fn main() -> i64 {\n    println("hello from thin client")\n    return 7\n}\n',
        )

        # 1. check (success matches cold core)
        cold_check = subprocess.run(
            [KOVA_CORE, "check", str(proj)], cwd=self.root, env=base_env, text=True, capture_output=True, timeout=60
        )
        thin_check = subprocess.run(
            [KOVA_THIN, "check", str(proj)], cwd=self.root, env=strict_env, text=True, capture_output=True, timeout=60
        )
        self.assertEqual(thin_check.returncode, 0, thin_check.stdout + thin_check.stderr)
        self.assertEqual(thin_check.returncode, cold_check.returncode)
        self.assertEqual(thin_check.stdout, cold_check.stdout)
        self.assertEqual(thin_check.stderr, cold_check.stderr)

        # 2. check (compile error: exact stderr + non-zero exit code)
        bad_file = self.root / "bad.kova"
        bad_file.write_text('fn main() -> i64 { return "not_an_int" }\n')
        cold_err = subprocess.run(
            [KOVA_CORE, "check", str(bad_file)], cwd=self.root, env=base_env, text=True, capture_output=True, timeout=60
        )
        thin_err = subprocess.run(
            [KOVA_THIN, "check", str(bad_file)], cwd=self.root, env=strict_env, text=True, capture_output=True, timeout=60
        )
        self.assertNotEqual(cold_err.returncode, 0)
        self.assertEqual(thin_err.returncode, cold_err.returncode)
        self.assertEqual(thin_err.stdout, cold_err.stdout)
        self.assertEqual(thin_err.stderr, cold_err.stderr)

        # 3. build + run built binary
        out_bin = self.root / "app_ok_bin"
        thin_build = subprocess.run(
            [KOVA_THIN, "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=strict_env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(thin_build.returncode, 0, thin_build.stdout + thin_build.stderr)
        self.assertTrue(out_bin.exists())
        run_built = subprocess.run([str(out_bin)], cwd=self.root, text=True, capture_output=True, timeout=15)
        self.assertEqual(run_built.returncode, 7)
        self.assertEqual(run_built.stdout, "hello from thin client\n")

        # 4. run with program args after `--` (including --no-daemon and --daemon!)
        args_proj = self._make_project(
            "app_args",
            'import std.os.{args}\n'
            'fn main() -> i64 {\n'
            '    let av = args()\n'
            '    defer av.drop()\n'
            '    let mut i: i64 = 1\n'
            '    while i < av.len() {\n'
            '        println("arg:" + av.index_get(i))\n'
            '        i += 1\n'
            '    }\n'
            '    return 7\n'
            '}\n',
        )
        thin_run = subprocess.run(
            [KOVA_THIN, "run", str(args_proj), "--", "hello", "--no-daemon", "--daemon"],
            cwd=self.root, env=strict_env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(thin_run.returncode, 7, thin_run.stdout + thin_run.stderr)
        self.assertEqual(thin_run.stdout, "arg:hello\narg:--no-daemon\narg:--daemon\n")

        # 5. test via thin client
        test_file = self.root / "sample_test.kova"
        test_file.write_text("@test\nfn test_thin_math() {\n    assert(3 * 7 == 21)\n}\n")
        thin_test = subprocess.run(
            [KOVA_THIN, "test", str(test_file)], cwd=self.root, env=strict_env, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(thin_test.returncode, 0, thin_test.stdout + thin_test.stderr)

        status = json.loads(
            subprocess.run(
                [KOVA_THIN, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root, env=base_env, text=True, capture_output=True, timeout=15,
            ).stdout
        )
        self.assertTrue(status["running"])
        self.assertGreaterEqual(status["requests_served"], 5)

    def test_cwd_and_env_isolation(self):
        sock = self._sock("iso.sock")
        base_env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        subprocess.run(
            [KOVA_THIN, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=base_env, check=True, capture_output=True, timeout=30,
        )

        proj_a = self._make_project(
            "proj_a",
            'import std.process.{env_get}\n'
            'fn main() -> i64 {\n'
            '    let v = env_get("KOVA_TEST_TAG") ?? { "unset" }\n'
            '    println("A:" + v)\n'
            '    return 11\n'
            '}\n',
        )
        proj_b = self._make_project(
            "proj_b",
            'import std.process.{env_get}\n'
            'fn main() -> i64 {\n'
            '    let v = env_get("KOVA_TEST_TAG") ?? { "unset" }\n'
            '    println("B:" + v)\n'
            '    return 22\n'
            '}\n',
        )

        env_a = dict(base_env, KOVA_DAEMON_STRICT="1", KOVA_TEST_TAG="alpha")
        env_b = dict(base_env, KOVA_DAEMON_STRICT="1")

        res_a = subprocess.run(
            [KOVA_THIN, "run", "."], cwd=proj_a, env=env_a, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(res_a.returncode, 11, res_a.stdout + res_a.stderr)
        self.assertEqual(res_a.stdout, "A:alpha\n")

        res_b = subprocess.run(
            [KOVA_THIN, "run", "."], cwd=proj_b, env=env_b, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(res_b.returncode, 22, res_b.stdout + res_b.stderr)
        self.assertEqual(res_b.stdout, "B:unset\n")

        b_a = subprocess.run(
            [KOVA_THIN, "build", ".", "-o", "rel_out"], cwd=proj_a, env=env_a, text=True, capture_output=True, timeout=120
        )
        b_b = subprocess.run(
            [KOVA_THIN, "build", ".", "-o", "rel_out"], cwd=proj_b, env=env_b, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(b_a.returncode, 0, b_a.stdout + b_a.stderr)
        self.assertEqual(b_b.returncode, 0, b_b.stdout + b_b.stderr)
        self.assertEqual(subprocess.run([str(proj_a / "rel_out")], capture_output=True).returncode, 11)
        self.assertEqual(subprocess.run([str(proj_b / "rel_out")], capture_output=True).returncode, 22)

    def test_autospawn_stop_and_fail_open_fallback(self):
        sock = self._sock("auto.sock")
        proj = self._make_project("auto_p", "fn main() -> i64 { return 0 }\n")
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock), KOVA_DAEMON_IDLE_SECS="30")

        self.assertFalse(sock.exists())
        res = subprocess.run(
            [KOVA_THIN, "check", str(proj)], cwd=self.root, env=env, text=True, capture_output=True, timeout=60
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(sock.exists())

        st = json.loads(
            subprocess.run(
                [KOVA_THIN, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
            ).stdout
        )
        self.assertTrue(st["running"])
        self.assertGreaterEqual(st["requests_served"], 1)

        stopped = json.loads(
            subprocess.run(
                [KOVA_THIN, "daemon", "stop", "--socket", str(sock), "--json"],
                cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
            ).stdout
        )
        self.assertTrue(stopped["stopped"])
        self.assertFalse(sock.exists())

        # Uncreatable socket path -> fail-open succeeds, strict fails.
        blocker = self.root / "not_a_dir"
        blocker.write_text("x")
        bad_sock = blocker / "d.sock"
        fail_open = subprocess.run(
            [KOVA_THIN, "check", str(proj)],
            cwd=self.root,
            env=_clean_env(self.cache, KOVA_DAEMON_SOCK=str(bad_sock)),
            text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(fail_open.returncode, 0, fail_open.stdout + fail_open.stderr)

        strict_fail = subprocess.run(
            [KOVA_THIN, "check", str(proj)],
            cwd=self.root,
            env=_clean_env(self.cache, KOVA_DAEMON_STRICT="1", KOVA_DAEMON_SOCK=str(bad_sock)),
            text=True, capture_output=True, timeout=30,
        )
        self.assertNotEqual(strict_fail.returncode, 0)
        self.assertIn("daemon unavailable", strict_fail.stderr)

    def test_no_daemon_flag_and_env_bypass_and_execv_fallback(self):
        sock = self._sock("bypass.sock")
        proj = self._make_project("bypass_p", "fn main() -> i64 { return 0 }\n")
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))

        # --no-daemon must NOT spawn daemon and must succeed via execv.
        no_d = subprocess.run(
            [KOVA_THIN, "check", "--no-daemon", str(proj)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(no_d.returncode, 0, no_d.stdout + no_d.stderr)
        self.assertFalse(sock.exists())

        # KOVA_DAEMON=0 must NOT spawn daemon and must succeed via execv.
        env_off = dict(env, KOVA_DAEMON="0")
        env_d = subprocess.run(
            [KOVA_THIN, "check", str(proj)],
            cwd=self.root, env=env_off, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(env_d.returncode, 0, env_d.stdout + env_d.stderr)
        self.assertFalse(sock.exists())

        # Non-daemon subcommand (`--version`) executes directly via execv.
        ver_thin = subprocess.run(
            [KOVA_THIN, "--version"], cwd=self.root, env=env, text=True, capture_output=True, timeout=15
        )
        ver_core = subprocess.run(
            [KOVA_CORE, "--version"], cwd=self.root, env=env, text=True, capture_output=True, timeout=15
        )
        self.assertEqual(ver_thin.returncode, ver_core.returncode)
        self.assertEqual(ver_thin.stdout, ver_core.stdout)
        self.assertFalse(sock.exists())

    def test_sibling_core_binary_resolution(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        thin_copy = bin_dir / "kova-thin"
        shutil.copy2(KOVA_THIN, thin_copy)
        sibling_core = bin_dir / "kova-core"
        sibling_core.symlink_to(KOVA_CORE)

        sock = self._sock("sibling.sock")
        proj = self._make_project("sib_p", "fn main() -> i64 { return 0 }\n")
        env = _clean_env(self.cache, include_core_bin=False, KOVA_DAEMON_SOCK=str(sock))
        res = subprocess.run(
            [str(thin_copy), "check", str(proj)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(sock.exists())

    def test_warm_thin_client_latency_benchmark(self):
        sock = self._sock("bench.sock")
        proj = self._make_project(
            "bench_proj",
            'import helper.{val}\nfn main() -> i64 { return val() }\n',
            extra_mod='package helper\npub fn val() -> i64 { return 42 }\n',
        )
        out_bin = proj / "bench_bin"
        cold_env = _clean_env(self.cache, KEEL_NOOP_FASTPATH="1", KEEL_CGU_CACHE="1")
        thin_env = dict(cold_env, KOVA_DAEMON_STRICT="1", KOVA_DAEMON_SOCK=str(sock))

        subprocess.run(
            [KOVA_THIN, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=thin_env, check=True, capture_output=True, timeout=30,
        )

        # Warm up both cold disk caches and daemon caches once before timing.
        subprocess.run([KOVA_CORE, "check", str(proj)], cwd=self.root, env=cold_env, check=True, capture_output=True)
        subprocess.run(
            [KOVA_CORE, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=cold_env, check=True, capture_output=True
        )
        subprocess.run([KOVA_THIN, "check", str(proj)], cwd=self.root, env=thin_env, check=True, capture_output=True)
        subprocess.run(
            [KOVA_THIN, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=thin_env, check=True, capture_output=True
        )

        def measure(fn, runs=5):
            samples = []
            for _ in range(runs):
                t0 = time.perf_counter()
                fn()
                samples.append((time.perf_counter() - t0) * 1000.0)
            return statistics.median(samples)

        cold_check_ms = measure(
            lambda: subprocess.run([KOVA_CORE, "check", str(proj)], cwd=self.root, env=cold_env, check=True, capture_output=True)
        )
        thin_check_ms = measure(
            lambda: subprocess.run([KOVA_THIN, "check", str(proj)], cwd=self.root, env=thin_env, check=True, capture_output=True)
        )

        cold_noop_ms = measure(
            lambda: subprocess.run(
                [KOVA_CORE, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=cold_env, check=True, capture_output=True
            )
        )
        thin_noop_ms = measure(
            lambda: subprocess.run(
                [KOVA_THIN, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=thin_env, check=True, capture_output=True
            )
        )

        helper = proj / "src" / "helper.kova"
        edit_counter = [100]

        def bump_helper():
            edit_counter[0] += 1
            helper.write_text(f"package helper\npub fn val() -> i64 {{ return {edit_counter[0]} }}\n")

        def run_cold_edit():
            bump_helper()
            subprocess.run(
                [KOVA_CORE, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=cold_env, check=True, capture_output=True
            )

        def run_thin_edit():
            bump_helper()
            subprocess.run(
                [KOVA_THIN, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=thin_env, check=True, capture_output=True
            )

        cold_edit_ms = measure(run_cold_edit, runs=5)
        thin_edit_ms = measure(run_thin_edit, runs=5)

        print(
            f"\n[bench-thin] check:      cold={cold_check_ms:.1f}ms | kova-thin={thin_check_ms:.1f}ms ({cold_check_ms / thin_check_ms:.2f}x)"
            f"\n[bench-thin] build noop: cold={cold_noop_ms:.1f}ms | kova-thin={thin_noop_ms:.1f}ms ({cold_noop_ms / thin_noop_ms:.2f}x)"
            f"\n[bench-thin] build edit: cold={cold_edit_ms:.1f}ms | kova-thin={thin_edit_ms:.1f}ms ({cold_edit_ms / thin_edit_ms:.2f}x)"
        )
        self.assertLess(thin_check_ms, cold_check_ms)
        self.assertLess(thin_noop_ms, cold_noop_ms)
        self.assertLess(thin_edit_ms, cold_edit_ms)
        self.assertLess(thin_noop_ms, 10.0)


if __name__ == "__main__":
    unittest.main()
