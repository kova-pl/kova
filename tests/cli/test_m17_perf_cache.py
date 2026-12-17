"""M17 Track B: C.debug `$poly` + package incremental cache AND daemon in-memory warm cache tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import resource
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def _raise_stack_limit() -> None:
    if sys.platform != "darwin":
        return
    stack = 32 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    if 0 < soft < stack and (hard == resource.RLIM_INFINITY or hard >= stack):
        try:
            resource.setrlimit(resource.RLIMIT_STACK, (stack, hard))
        except (ValueError, OSError):
            pass


def _nm_symbols(binary: Path) -> list[str]:
    return subprocess.check_output(["nm", str(binary)], text=True).splitlines()


def _parse_pir_timings(stderr: str) -> dict[str, int]:
    return {
        phase: int(us)
        for phase, us in re.findall(r"^kova pir timing (\w+) us=(\d+)", stderr, re.MULTILINE)
    }


class M17PerfCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _raise_stack_limit()
        if not KOVA.is_file():
            raise unittest.SkipTest(f"kova compiler binary not found at {KOVA}")

    def setUp(self):
        # Keep temp dir under /tmp so AF_UNIX sun_path stays well under macOS 104-byte limit.
        self._tmp = tempfile.TemporaryDirectory(prefix="m17c-", dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.cache = self.root / "global-cache"
        self.cache.mkdir()
        self._sockets: list[Path] = []
        self.addCleanup(self._stop_all_daemons)

    def _env(self, **overrides: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        if "KEEL_BACKEND_RSP" in os.environ:
            env["KEEL_BACKEND_RSP"] = os.environ["KEEL_BACKEND_RSP"]
        elif (ROOT / "build" / "keel_backend_libs.rsp").is_file():
            env["KEEL_BACKEND_RSP"] = str(ROOT / "build" / "keel_backend_libs.rsp")
        env.update(
            KEEL_CGU_CACHE="1",
            KEEL_GLOBAL_CACHE_DIR=str(self.cache),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )
        env.update(overrides)
        return env

    def _stop_all_daemons(self):
        for sock in self._sockets:
            if sock.exists():
                try:
                    subprocess.run(
                        [str(KOVA), "daemon", "stop", "--socket", str(sock)],
                        cwd=self.root,
                        env=self._env(),
                        capture_output=True,
                        timeout=10,
                    )
                except Exception:
                    pass

    def _sock(self, name: str = "d.sock") -> Path:
        path = self.root / name
        self._sockets.append(path)
        return path

    def _make_project(self, name: str, files: dict[str, str]) -> Path:
        proj = self.root / name
        src = proj / "src"
        src.mkdir(parents=True, exist_ok=True)
        (proj / "mod.kova").write_text(f'Mod {{ name: "{name}", paths: ["src"] }}\n')
        for rel, text in files.items():
            target = src / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        return proj

    def _build_json(self, target: Path, out: Path, *extra_args: str, cwd: Path | None = None, **env_overrides: str):
        env = self._env(**env_overrides)
        res = subprocess.run(
            [str(KOVA), "build", str(target), "--timings", "--format=json", *extra_args, "-o", str(out)],
            cwd=cwd or self.root,
            text=True,
            capture_output=True,
            timeout=180,
            env=env,
        )
        self.assertEqual(res.returncode, 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        json_lines = [line for line in res.stdout.splitlines() if line.startswith("{")]
        timings = [json.loads(line) for line in json_lines if "project_resolve_us" in line][-1]
        return timings, res.stderr

    def _run_bin(self, binary: Path, expected_rc: int | None = None, expected_stdout: str | None = None):
        res = subprocess.run([str(binary)], cwd=binary.parent, text=True, capture_output=True, timeout=30)
        if expected_rc is not None:
            self.assertEqual(res.returncode, expected_rc, res.stdout + res.stderr)
        if expected_stdout is not None:
            self.assertEqual(res.stdout.strip(), expected_stdout, res.stdout + res.stderr)
        return res

    def test_c_debug_poly_private_edit_hits_package_cache_and_preserves_mono_and_release(self):
        from bench_m13_workload import expected_output, generate, private_edit

        proj = self.root / "case_c_dbg"
        proj.mkdir()
        leaf = generate(proj, "C", "kova")
        out = proj / "app"
        local_cache = str(proj / "local-cache")
        bridge_cache = str(proj / "bridge-cache")

        # 1. First C.debug build (--opt=0, $poly active)
        t_first, _ = self._build_json(
            proj, out, "--opt=0", cwd=proj,
            KEEL_LOCAL_CACHE_DIR=local_cache,
            KEEL_BRIDGE_WORKER_CACHE_DIR=bridge_cache,
            KOVA_PIR_TIMINGS="1",
        )
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C")))
        syms_first = _nm_symbols(out)
        fold_syms = [s for s in syms_first if "keel_fn_fold" in s]
        self.assertEqual(len(fold_syms), 12, f"expected 12 $poly fold functions, got {len(fold_syms)}")
        self.assertTrue(all("$poly$" in s for s in fold_syms))

        # 2. Private edit in pkg11 MUST hit package-level incremental cache (splice) in C.debug!
        private_edit(leaf)
        t_priv, stderr_priv = self._build_json(
            proj, out, "--opt=0", cwd=proj,
            KEEL_LOCAL_CACHE_DIR=local_cache,
            KEEL_BRIDGE_WORKER_CACHE_DIR=bridge_cache,
            KOVA_PIR_TIMINGS="1",
        )
        pir_us = _parse_pir_timings(stderr_priv)
        self.assertFalse(t_priv.get("noop_fastpath", False), t_priv)
        self.assertGreaterEqual(t_priv.get("frontend_package_hits", 0), 12, t_priv)
        self.assertEqual(t_priv.get("frontend_patch_hits", 0), 1, t_priv)
        self.assertEqual(t_priv.get("frontend_invalidations", 0), 0, t_priv)
        self.assertGreaterEqual(t_priv.get("cgu_hits", 0), 12, t_priv)
        self.assertGreater(pir_us.get("sub_splice_forms", 0), 0, pir_us)
        self.assertGreater(pir_us.get("sub_splice_patch", 0), 0, pir_us)
        self.assertEqual(pir_us.get("sub_cap_lower_source", 0), 0, pir_us)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C") + 2))

        # 3. Verify KEEL_DEBUG_MONO=1 opt-out and --release remain 100% sound in the same workspace
        out_mono = proj / "app_mono"
        self._build_json(
            proj, out_mono, "--opt=0", cwd=proj,
            KEEL_LOCAL_CACHE_DIR=local_cache,
            KEEL_BRIDGE_WORKER_CACHE_DIR=bridge_cache,
            KEEL_DEBUG_MONO="1",
        )
        self._run_bin(out_mono, expected_rc=0, expected_stdout=str(expected_output("C") + 2))
        syms_mono = _nm_symbols(out_mono)
        fold_mono = [s for s in syms_mono if "keel_fn_fold" in s]
        self.assertEqual(len(fold_mono), 384)
        self.assertFalse(any("$poly$" in s for s in fold_mono))

        out_rel = proj / "app_rel"
        self._build_json(
            proj, out_rel, "--release", cwd=proj,
            KEEL_LOCAL_CACHE_DIR=local_cache,
            KEEL_BRIDGE_WORKER_CACHE_DIR=bridge_cache,
        )
        self._run_bin(out_rel, expected_rc=0, expected_stdout=str(expected_output("C") + 2))
        self.assertFalse(any("$poly$" in s for s in _nm_symbols(out_rel)))

    def test_negative_soundness_trait_impl_generic_body_and_signature_invalidation(self):
        proj = self._make_project("poly_sound", {
            "pkg_a/pkg_a.kova": """package ps.pkg_a
pub trait Calc { fn eval(self, x: i64) -> i64 }
pub struct BaseOp { k: i64 }
impl Calc for BaseOp { fn eval(self, x: i64) -> i64 { return x + self.k } }
pub fn base_val() -> i64 { return 10 }
""",
            "pkg_b/pkg_b.kova": """package ps.pkg_b
trait Step { fn step(self, x: i64) -> i64 }
fn fold[T: Step](op: T, x: i64) -> i64 {
    return op.step(x) + 1
}
fn bias() -> i64 { return 3 }
struct Add { k: i64 }
struct Mul { k: i64 }
impl Step for Add { fn step(self, x: i64) -> i64 { return x + self.k } }
impl Step for Mul { fn step(self, x: i64) -> i64 { return x * self.k } }
pub fn run_b(v: i64) -> i64 {
    let a = fold[Add](Add { k: 4 }, v)
    let b = fold[Mul](Mul { k: 2 }, a)
    return b + bias()
}
""",
            "main.kova": """package ps.main
import pkg_a.{base_val}
import pkg_b.{run_b}
@io
pub fn main() -> i64 {
    let r = run_b(base_val())
    println(f"{r}")
    return 0
}
""",
        })
        out = proj / "app"
        local_cache = str(proj / "local-cache")
        pkg_b = proj / "src" / "pkg_b" / "pkg_b.kova"

        # Initial: v=10 -> a=(10+4)+1=15 -> b=(15*2)+1=31 -> 31+3 = 34
        self._build_json(proj, out, "--opt=0", cwd=proj, KEEL_LOCAL_CACHE_DIR=local_cache)
        self._run_bin(out, expected_rc=0, expected_stdout="34")
        self.assertTrue(any("$poly$" in s for s in _nm_symbols(out)))

        # 1. Private bias edit -> hits package cache
        pkg_b.write_text(pkg_b.read_text().replace("return 3 }", "return 5 }"))
        t1, _ = self._build_json(proj, out, "--opt=0", cwd=proj, KEEL_LOCAL_CACHE_DIR=local_cache)
        self.assertGreater(t1.get("frontend_package_hits", 0), 0, t1)
        self._run_bin(out, expected_rc=0, expected_stdout="36")

        # 2. Edit trait impl method body -> output MUST update accurately (no stale impl!)
        # Add.step: x + self.k -> x + self.k * 2 => a=(10+8)+1=19 -> b=39 -> 39+5 = 44
        pkg_b.write_text(pkg_b.read_text().replace("return x + self.k }", "return x + self.k * 2 }"))
        self._build_json(proj, out, "--opt=0", cwd=proj, KEEL_LOCAL_CACHE_DIR=local_cache)
        self._run_bin(out, expected_rc=0, expected_stdout="44")

        # 3. Edit generic function body (`fold`) -> output MUST update accurately!
        # fold: op.step(x) + 1 -> op.step(x) + 10 => a=18+10=28 -> b=56+10=66 -> 66+5 = 71
        pkg_b.write_text(pkg_b.read_text().replace("return op.step(x) + 1", "return op.step(x) + 10"))
        self._build_json(proj, out, "--opt=0", cwd=proj, KEEL_LOCAL_CACHE_DIR=local_cache)
        self._run_bin(out, expected_rc=0, expected_stdout="71")

        # 4. Edit trait method signature (takes extra i64 param) -> MUST invalidate cleanly and update!
        pkg_b.write_text("""package ps.pkg_b
trait Step { fn step(self, x: i64, bonus: i64) -> i64 }
fn fold[T: Step](op: T, x: i64) -> i64 {
    return op.step(x, 7) + 10
}
fn bias() -> i64 { return 5 }
struct Add { k: i64 }
struct Mul { k: i64 }
impl Step for Add { fn step(self, x: i64, bonus: i64) -> i64 { return x + self.k * 2 + bonus } }
impl Step for Mul { fn step(self, x: i64, bonus: i64) -> i64 { return x * self.k + bonus } }
pub fn run_b(v: i64) -> i64 {
    let a = fold[Add](Add { k: 4 }, v)
    let b = fold[Mul](Mul { k: 2 }, a)
    return b + bias()
}
""")
        # a = (10 + 8 + 7) + 10 = 35; b = (35 * 2 + 7) + 10 = 87; 87 + 5 = 92
        t4, _ = self._build_json(proj, out, "--opt=0", cwd=proj, KEEL_LOCAL_CACHE_DIR=local_cache)
        self.assertGreater(t4.get("frontend_invalidations", 0), 0, t4)
        self._run_bin(out, expected_rc=0, expected_stdout="92")

    @unittest.skipIf(os.name == "nt", "AF_UNIX daemon requires POSIX host")
    def test_warm_daemon_in_memory_cache_hits_toggles_and_external_invalidation(self):
        from bench_m13_workload import expected_output, generate

        sock = self._sock("warm.sock")
        proj = self.root / "daemon_c"
        proj.mkdir()
        leaf = generate(proj, "C", "kova")
        out = proj / "app"
        local_cache = proj / "local-cache"
        bridge_cache = proj / "bridge-cache"

        start_env = self._env(KOVA_DAEMON_SOCK=str(sock))
        started = subprocess.run(
            [str(KOVA), "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=start_env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)

        common_daemon_env = dict(
            KOVA_DAEMON="1",
            KOVA_DAEMON_STRICT="1",
            KOVA_DAEMON_SOCK=str(sock),
            KEEL_LOCAL_CACHE_DIR=str(local_cache),
            KEEL_BRIDGE_WORKER_CACHE_DIR=str(bridge_cache),
            KEEL_DEBUG_FRONTEND="1",
            KOVA_PIR_TIMINGS="1",
        )

        # 1. First build in warm daemon (C.debug)
        self._build_json(proj, out, "--opt=0", cwd=proj, **common_daemon_env)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C")))

        # 2. Private edit 1 (3 -> 5): MUST hit warm KPRF + warm KPRC + warm KPRI in-memory caches!
        leaf.write_text(leaf.read_text().replace("return 3 }", "return 5 }"))
        t1, err1 = self._build_json(proj, out, "--opt=0", cwd=proj, **common_daemon_env)
        self.assertGreaterEqual(t1.get("frontend_package_hits", 0), 12, t1)
        self.assertEqual(t1.get("frontend_patch_hits", 0), 1, t1)
        self.assertEqual(t1.get("frontend_invalidations", 0), 0, t1)
        self.assertIn("warm KPRF cache hit", err1, err1)
        self.assertIn("warm KPRC snapshot cache hit", err1, err1)
        self.assertIn("warm KPRI reader-index cache hit", err1, err1)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C") + 2))

        # 3. Private edit 2 (5 -> 11): MUST hit warm caches again with updated output (no staleness!)
        leaf.write_text(leaf.read_text().replace("return 5 }", "return 11 }"))
        t2, err2 = self._build_json(proj, out, "--opt=0", cwd=proj, **common_daemon_env)
        self.assertGreaterEqual(t2.get("frontend_package_hits", 0), 12, t2)
        self.assertIn("warm KPRF cache hit", err2, err2)
        self.assertIn("warm KPRC snapshot cache hit", err2, err2)
        self.assertIn("warm KPRI reader-index cache hit", err2, err2)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C") + 8))

        # 4. Toggle back (11 -> 3): exact original output, zero stale data
        leaf.write_text(leaf.read_text().replace("return 11 }", "return 3 }"))
        t3, err3 = self._build_json(proj, out, "--opt=0", cwd=proj, **common_daemon_env)
        self.assertGreaterEqual(t3.get("frontend_package_hits", 0), 12, t3)
        self.assertIn("warm KPRF cache hit", err3, err3)
        self.assertIn("warm KPRC snapshot cache hit", err3, err3)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C")))

        # 5. External corruption of `.kprf` on disk MUST NOT be served from stale memory cache!
        kprf_files = list(local_cache.rglob("*.kprf"))
        self.assertTrue(kprf_files, "expected .kprf file in local cache")
        for kp in kprf_files:
            raw = bytearray(kp.read_bytes())
            # Flip payload bytes after 40-byte header so file size stays identical but mtime/content change
            raw[-16] ^= 0xFF
            kp.write_bytes(bytes(raw))
        leaf.write_text(leaf.read_text().replace("return 3 }", "return 7 }"))
        t4, err4 = self._build_json(proj, out, "--opt=0", cwd=proj, **common_daemon_env)
        self.assertNotIn("warm KPRF cache hit", err4, err4)
        self.assertGreater(t4.get("frontend_invalidations", 0), 0, t4)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C") + 4))

        # 6. Subsequent edit (7 -> 9) recovers and hits warm caches again!
        leaf.write_text(leaf.read_text().replace("return 7 }", "return 9 }"))
        t5, err5 = self._build_json(proj, out, "--opt=0", cwd=proj, **common_daemon_env)
        self.assertGreaterEqual(t5.get("frontend_package_hits", 0), 12, t5)
        self.assertIn("warm KPRF cache hit", err5, err5)
        self.assertIn("warm KPRC snapshot cache hit", err5, err5)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C") + 6))

        # 7. KEEL_WARM_MEM_CACHE=0 cleanly disables in-memory warm cache while remaining sound
        leaf.write_text(leaf.read_text().replace("return 9 }", "return 13 }"))
        t6, err6 = self._build_json(
            proj, out, "--opt=0", cwd=proj,
            **dict(common_daemon_env, KEEL_WARM_MEM_CACHE="0"),
        )
        self.assertGreaterEqual(t6.get("frontend_package_hits", 0), 12, t6)
        self.assertNotIn("warm KPRF cache hit", err6, err6)
        self.assertNotIn("warm KPRC snapshot cache hit", err6, err6)
        self._run_bin(out, expected_rc=0, expected_stdout=str(expected_output("C") + 10))


if __name__ == "__main__":
    unittest.main()
