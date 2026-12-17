"""M17 Track C tests: parallel indexed LLVM lowering, scoped shard emission, and worker determinism."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from bench_m13_workload import expected_output, generate, private_edit  # noqa: E402

EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


def clean_env(work: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("KEEL_", "KOVA_")) or k == "KEEL_BACKEND_RSP"
    }
    env.update(
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KEEL_GLOBAL_CACHE_DIR=str(work / "global"),
        KEEL_LOCAL_CACHE_DIR=str(work / "local"),
        KEEL_BRIDGE_WORKER_CACHE_DIR=str(work / "bridge"),
        KEEL_NOOP_FASTPATH="0",
    )
    rsp = KOVA.with_name("keel_backend_libs.rsp")
    if rsp.is_file():
        env.setdefault("KEEL_BACKEND_RSP", str(rsp))
    return env


def run_build(work: Path, env: dict[str, str], output: Path, profile_flag: str, *extra: str) -> tuple[dict, str]:
    res = subprocess.run(
        [str(KOVA), "build", ".", profile_flag, "--verify-llvm", "--timings", "--format=json", "-o", str(output), *extra],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if res.returncode != 0:
        raise AssertionError(f"build failed ({res.returncode}):\n{res.stdout}\n{res.stderr}")
    records = [json.loads(line) for line in res.stdout.splitlines() if line.startswith("{")]
    timings = [r for r in records if "cgu_total" in r][-1]
    return timings, res.stderr


class ParallelLlvmLowerTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")

    def test_c_debug_and_release_workers_determinism_and_verify_llvm(self):
        for profile, flag in (("debug", "--opt=0"), ("release", "--release")):
            if profile == "release" and os.name == "nt":
                continue
            with self.subTest(profile=profile), tempfile.TemporaryDirectory(prefix=f"kova-m17-par-{profile}-") as tmp:
                root = Path(tmp).resolve()
                project = root / "proj"
                project.mkdir()
                leaf = generate(project, "C", "kova")
                output = project / f"app{EXE}"

                baseline_bytes = None
                last_env = None
                for workers in ("1", "4", "auto"):
                    cache_root = root / f"cache-{workers}"
                    env = clean_env(cache_root)
                    if workers != "auto":
                        env["KEEL_CGU_WORKERS"] = workers
                    output.unlink(missing_ok=True)
                    timings, _ = run_build(project, env, output, flag)
                    self.assertEqual(timings["cgu_total"], 13, timings)
                    self.assertEqual(timings["cgu_misses"], 13, timings)
                    actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
                    self.assertEqual(actual, expected_output("C"))
                    if profile == "release":
                        artifact = output.read_bytes()
                        if baseline_bytes is None:
                            baseline_bytes = artifact
                        else:
                            self.assertEqual(
                                artifact,
                                baseline_bytes,
                                f"non-deterministic {profile} binary for KEEL_CGU_WORKERS={workers}",
                            )
                    last_env = env

                # Incremental private edit must keep 12/13 CGU cache hits.
                private_edit(leaf)
                inc_timings, _ = run_build(project, last_env, output, flag)
                self.assertEqual(inc_timings["cgu_total"], 13, inc_timings)
                self.assertEqual(inc_timings["cgu_hits"], 12, inc_timings)
                self.assertEqual(inc_timings["cgu_misses"], 1, inc_timings)
                actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
                self.assertEqual(actual, expected_output("C") + 2)

    def test_cross_cgu_closures_dyn_traits_and_nested_types(self):
        with tempfile.TemporaryDirectory(prefix="kova-m17-scoped-ir-") as tmp:
            root = Path(tmp).resolve()
            proj = root / "proj"
            (proj / "src" / "a").mkdir(parents=True)
            (proj / "src" / "b").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "scoped_ir", version: "0.1.0", kova: "0.2.0", paths: ["src", "mod.kova"], capabilities: [], }\n'
            )
            (proj / "src" / "a" / "a.kova").write_text(
                "package scoped.a\n"
                "pub trait Adder { fn add(self, x: i64) -> i64 }\n"
                "pub struct Bias { pub v: i64 }\n"
                "pub struct UnusedStructA { pub x: i64, pub y: i64 }\n"
                "impl Adder for Bias { fn add(self, x: i64) -> i64 { return x + self.v } }\n"
                "pub fn unused_a(u: UnusedStructA) -> i64 { return u.x + u.y }\n"
                "pub fn make_adder(v: i64) -> dyn Adder { return Bias { v: v } }\n"
                "@io\n"
                "pub fn apply_closure(f: fn(i64) -> i64, x: i64) -> i64 { return f(x) }\n"
            )
            (proj / "src" / "b" / "b.kova").write_text(
                "package scoped.b\n"
                "import a\n"
                "pub struct UnusedStructB { pub z: i64 }\n"
                "pub fn unused_b(u: UnusedStructB) -> i64 { return u.z * 2 }\n"
                "pub fn bump(x: i64) -> i64 { return x + 7 }\n"
                "@io\n"
                "pub fn compute(base: i64) -> i64 {\n"
                "    let d = make_adder(5)\n"
                "    let c = |n: i64| -> i64 { return bump(n) + 1 }\n"
                "    return d.add(apply_closure(c, base))\n"
                "}\n"
            )
            (proj / "src" / "main.kova").write_text(
                "package scoped.main\n"
                "import b\n"
                "@io\n"
                "pub fn main() -> i64 {\n"
                '    println(f"{compute(10)}")\n'
                "    return 0\n"
                "}\n"
            )
            output = proj / f"app{EXE}"
            for flag in ("--opt=0", "--release"):
                if flag == "--release" and os.name == "nt":
                    continue
                with self.subTest(flag=flag):
                    env = clean_env(root / f"cache-{flag.strip('-')}")
                    env["KEEL_CGU_COUNT"] = "4"
                    env["KEEL_CGU_WORKERS"] = "4"
                    output.unlink(missing_ok=True)
                    run_build(proj, env, output, flag)
                    actual = subprocess.check_output([str(output)], cwd=proj, timeout=30).strip()
                    self.assertEqual(actual, b"23")


if __name__ == "__main__":
    unittest.main()
