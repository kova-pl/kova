"""M14 Track B tests: CGU scaling, collision-free sharding, incremental locality, and worker determinism."""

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
SYMBOL_TABLES = {"__.SYMDEF", "__.SYMDEF SORTED", "__.SYMDEF_64", "__.SYMDEF_64 SORTED"}


def clean_env(work: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("KEEL_", "KOVA_")) or k == "KEEL_BACKEND_RSP"
    }
    env.update(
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


def run_build(work: Path, env: dict[str, str], output: Path, *extra: str) -> tuple[dict, str]:
    res = subprocess.run(
        [str(KOVA), "build", ".", "--release", "--timings", "--format=json", "-o", str(output), *extra],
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


@unittest.skipIf(os.name == "nt", "release CGUs are disabled for COFF")
class CguM14ScalingTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")

    def test_c_release_collision_free_and_worker_determinism(self):
        with tempfile.TemporaryDirectory(prefix="kova-m14-cgu-det-") as tmp:
            root = Path(tmp).resolve()
            project = root / "proj"
            project.mkdir()
            leaf = generate(project, "C", "kova")
            output = project / f"app{EXE}"

            baseline_bytes = None
            last_env = None
            for jobs in (1, 2, 4, 8, 12):
                with self.subTest(jobs=jobs):
                    cache_root = root / f"cache-j{jobs}"
                    env = clean_env(cache_root)
                    env["KEEL_CGU_JOBS"] = str(jobs)
                    output.unlink(missing_ok=True)
                    timings, stderr = run_build(project, env, output)
                    self.assertEqual(timings["cgu_total"], 13, timings)
                    self.assertEqual(timings["cgu_hits"], 0, timings)
                    self.assertEqual(timings["cgu_misses"], 13, timings)
                    self.assertNotIn("kova cgu ", stderr)
                    actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
                    self.assertEqual(actual, expected_output("C"))
                    artifact = output.read_bytes()
                    if baseline_bytes is None:
                        baseline_bytes = artifact
                    else:
                        self.assertEqual(artifact, baseline_bytes, f"non-deterministic binary for KEEL_CGU_JOBS={jobs}")
                    last_env = env

            # Private edit in pkg11 must hit 12/13 shards and recompile only pkg11.
            private_edit(leaf)
            inc_timings, _ = run_build(project, last_env, output)
            self.assertEqual(inc_timings["cgu_total"], 13, inc_timings)
            self.assertEqual(inc_timings["cgu_hits"], 12, inc_timings)
            self.assertEqual(inc_timings["cgu_misses"], 1, inc_timings)
            actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
            self.assertEqual(actual, expected_output("C") + 2)
            inc_bytes = output.read_bytes()

            # Uncached rebuild after private edit must be byte-identical to incremental build.
            cold_env = dict(last_env, KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0")
            output.unlink(missing_ok=True)
            cold_timings, _ = run_build(project, cold_env, output)
            self.assertEqual(cold_timings["cgu_total"], 13, cold_timings)
            self.assertEqual(cold_timings["cgu_misses"], 13, cold_timings)
            self.assertEqual(output.read_bytes(), inc_bytes)

    def test_explicit_cgu_count_contracts(self):
        for requested, expected_total in (("1", 0), ("4", 4), ("8", 8), ("16", 16)):
            with self.subTest(requested=requested), tempfile.TemporaryDirectory(prefix=f"kova-m14-cgu-c{requested}-") as tmp:
                root = Path(tmp).resolve()
                project = root / "proj"
                project.mkdir()
                leaf = generate(project, "C", "kova")
                output = project / f"app{EXE}"
                env = clean_env(root / "cache")
                env["KEEL_CGU_COUNT"] = requested
                timings, _ = run_build(project, env, output)
                self.assertEqual(timings["cgu_total"], expected_total, timings)
                self.assertEqual(timings["cgu_misses"], expected_total, timings)
                actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
                self.assertEqual(actual, expected_output("C"))

                if expected_total >= 4:
                    private_edit(leaf)
                    inc, _ = run_build(project, env, output)
                    self.assertEqual(inc["cgu_total"], expected_total, inc)
                    self.assertEqual(inc["cgu_hits"], expected_total - 1, inc)
                    self.assertEqual(inc["cgu_misses"], 1, inc)
                    actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
                    self.assertEqual(actual, expected_output("C") + 2)

    def test_cgu_timings_env_flag(self):
        with tempfile.TemporaryDirectory(prefix="kova-m14-cgu-trace-") as tmp:
            root = Path(tmp).resolve()
            project = root / "proj"
            project.mkdir()
            generate(project, "A", "kova")
            output = project / f"app{EXE}"
            env = clean_env(root / "cache")
            env["KOVA_CGU_TIMINGS"] = "1"
            timings, stderr = run_build(project, env, output)
            self.assertEqual(timings["cgu_total"], 5, timings)
            self.assertIn("kova cgu partition ", stderr)
            self.assertIn("kova cgu dynamic ", stderr)
            actual = int(subprocess.check_output([str(output)], cwd=project, timeout=30).strip())
            self.assertEqual(actual, expected_output("A"))

    def test_bootstrap_archive_member_count_contract(self):
        with tempfile.TemporaryDirectory(prefix="kova-m14-cgu-ar-") as tmp:
            root = Path(tmp).resolve()
            project = root / "proj"
            project.mkdir()
            generate(project, "A", "kova")
            for requested in ("1", "4", "auto"):
                with self.subTest(requested=requested):
                    output = root / f"app-{requested}{EXE}"
                    archive = root / f"app-{requested}.a"
                    env = clean_env(root / f"cache-{requested}")
                    env.update(
                        KEEL_KEEP_SELF_LINK_ARCHIVE="1",
                        KEEL_CGU_CACHE="0",
                        KEEL_FRONTEND_CACHE="0",
                        KEEL_CGU_COUNT=requested,
                    )
                    res = subprocess.run(
                        [
                            str(KOVA),
                            "build",
                            str(project / "src/main.kova"),
                            "--release",
                            "--self-link",
                            f"--keep-obj={archive}",
                            "--timings",
                            "--format=json",
                            "-o",
                            str(output),
                        ],
                        cwd=project,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    records = [json.loads(line) for line in res.stdout.splitlines() if line.startswith("{")]
                    timings = [r for r in records if "cgu_total" in r][-1]
                    total = timings["cgu_total"]
                    listing = subprocess.check_output(["ar", "t", str(archive)], text=True).splitlines()
                    members = sum(name not in SYMBOL_TABLES for name in listing)
                    self.assertEqual(members, max(1, total), (requested, members, total))
                    self.assertGreaterEqual(members, 1)
                    self.assertLessEqual(members, 64)
                    if requested != "auto":
                        self.assertEqual(members, int(requested))


if __name__ == "__main__":
    unittest.main()
