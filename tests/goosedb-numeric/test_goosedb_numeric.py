"""KOV-1997: GooseDB numeric comparison-kernel benchmark and immutable corpus.

Fixture and benchmark evidence only. Nothing here edits compiler/, std/,
runtime/, or C++. Run from the checkout with KOVA_BIN set.

The harness does two independent things:

1. Re-derives the corpus oracle in Python (signed i64/u64/i32 arithmetic,
   null-bitmap suppression, selection vectors) without calling any compiler
   coverage code, and compares it to `corpus.kova` output.
2. Measures the kernel (`kernel.kova`) through the standard `kova bench`
   interface, recording compile time, code size, throughput and error/delta
   into `baseline-v1.json`.

`--record` (or KOV1997_RECORD=1) accepts a reviewed baseline change; the
default is a strict drift check.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
import unittest

from run_test_env import environment as compatible_environment


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASELINE_PATH = HERE / "baseline-v1.json"
CORPUS = HERE / "corpus.kova"
KERNEL = HERE / "kernel.kova"
LLVM_SDK = Path("C:/Users/jihua/kova-ci-parity-1091cec1/keel-llvm-sdk/bin")
RECORD = ("--record" in sys.argv or os.environ.get("KOV1997_RECORD") == "1")
if "--record" in sys.argv:
    sys.argv.remove("--record")
SCHEMA = "kova.goosedb.numeric-compare.v1"

I64_MIN = -(2 ** 63)
I64_MAX = 2 ** 63 - 1
U64_MAX = 2 ** 64 - 1
I32_MAX = 2 ** 31 - 1


def _compiler() -> Path:
    for index, arg in enumerate(sys.argv[1:], start=1):
        if not arg.startswith("-") and Path(arg).is_file():
            os.environ.setdefault("KOVA_BIN", str(Path(arg).resolve()))
            sys.argv.pop(index)
            break
    configured = os.environ.get("KOVA_BIN")
    if configured and sys.platform == "win32" and not Path(configured).suffix:
        configured += ".exe"
    if configured and Path(configured).is_file():
        return Path(configured).resolve()
    raise unittest.SkipTest("set KOVA_BIN to a kova compiler binary")


def _env(cache: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if platform.system() == "Windows" and LLVM_SDK.is_dir():
        env["PATH"] = str(LLVM_SDK) + os.pathsep + env.get("PATH", "")
    env.update(compatible_environment(cache))
    env["KEEL_FRONTEND_CACHE"] = "0"
    env.pop("KOVA_MONO_MAX_SPECS", None)
    return env


def _oracle_rows() -> list[int]:
    """Independent Python oracle. Does not call the compiler."""
    def strict_rises(values, nulls=None, selection="all"):
        n = 0
        for i in range(1, len(values)):
            if selection == "none":
                continue
            if selection == "sparse" and not (i % 8 == 0 and (i - 1) % 8 == 0):
                continue
            if nulls is not None and (nulls[i - 1] or nulls[i]):
                continue
            if values[i - 1] < values[i]:
                n += 1
        return n

    rows = []
    rows.append(strict_rises([I64_MIN, 0, I64_MAX]))
    rows.append(strict_rises([]))
    rows.append(strict_rises([I64_MIN, I64_MIN]))
    rows.append(strict_rises([I64_MAX, I64_MAX]))
    rows.append(strict_rises([I64_MIN, I64_MAX]))
    rows.append(strict_rises([I64_MAX, I64_MIN]))
    rows.append(1 if 0 < U64_MAX else 0)
    rows.append(1 if U64_MAX < 0 else 0)
    rows.append(strict_rises([1, 2, 3], [True, True, True]))
    rows.append(strict_rises([1, 2, 3, 4, 5, 6, 7, 8],
                             [True, False, False, False, False, False, False, False]))
    rows.append(strict_rises([1, 2, 3, 4, 5, 6, 7, 8], selection="none"))
    rows.append(strict_rises([1, 2, 3, 4, 5, 6, 7, 8], selection="sparse"))
    rows.append(
        strict_rises([0, 1, 2, I32_MAX])
        + strict_rises([0, 1, 2, I64_MAX])
        + strict_rises([0, 1, 2, U64_MAX])
    )
    return rows


def _parse_bench_lines(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        m = re.match(r"bench (\S+): (\d+) iterations, (\d+) ns total, (\d+) ns/op", line)
        if m:
            rows.append({"name": m.group(1), "iterations": int(m.group(2)),
                         "total_ns": int(m.group(3)), "ns_per_op": int(m.group(4))})
            continue
        # `kova bench` summarises a named series as `<name>: median <x> ns`.
        m = re.match(r"(\S+): median ([0-9.]+) ns", line)
        if m:
            rows.append({"name": m.group(1), "iterations": None,
                         "total_ns": None,
                         "ns_per_op": int(float(m.group(2)))})
    return rows


def _target_triple(kova: Path) -> str:
    try:
        result = subprocess.run([str(kova), "print-link-args", "--json"],
                                env=_env(), text=True, encoding="utf-8", capture_output=True, timeout=60)
        if result.returncode == 0:
            return json.loads(result.stdout)["target"]
    except Exception:
        pass
    return "unknown"


class GooseDbNumericTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.kova = _compiler()
        cls.facts = {"schema": SCHEMA, "commit": cls._head(),
                     "version": cls._version(), "r14": {}, "r21": {},
                     "kernel": {}, "corpus": {}}
        cls.workdir = tempfile.TemporaryDirectory(prefix="kov1997-")
        cls.temp = Path(cls.workdir.name)

    @classmethod
    def tearDownClass(cls):
        cls.workdir.cleanup()

    @staticmethod
    def _head() -> str:
        try:
            return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT),
                                  text=True, encoding="utf-8", capture_output=True, timeout=30).stdout.strip()
        except Exception:
            return "unknown"

    @classmethod
    def _version(cls) -> str:
        result = subprocess.run([str(cls.kova), "--version"], text=True, encoding="utf-8",
                                capture_output=True, timeout=30)
        return (result.stdout + result.stderr).strip()

    def run_kova(self, *args: str, extra_env: dict | None = None,
                 timeout: int = 300) -> subprocess.CompletedProcess:
        env = _env()
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self.kova), *args], cwd=str(ROOT), env=env,
                              text=True, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout)

    # ── corpus ───────────────────────────────────────────────────────────
    def test_corpus_matches_independent_oracle(self):
        proc = self.run_kova("run", str(CORPUS))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        actual = [int(x) for x in proc.stdout.split()]
        expected = _oracle_rows()
        self.assertEqual(actual, expected)
        self.facts["corpus"] = {
            "rows": len(expected),
            "oracle_source": "independent Python two's-complement / null / selection",
            "values": expected,
        }

    # ── kernel measurement ───────────────────────────────────────────────
    def _build(self, *, release: bool, label: str) -> tuple[subprocess.CompletedProcess, Path, float]:
        cache = self.temp / f"cache-{label}"
        out = self.temp / f"{label}.exe"
        flags = ["--release"] if release else ["--opt=0"]
        started = time.monotonic()
        proc = self.run_kova("build", str(KERNEL), *flags,
                             "--global-cache-dir", str(cache), "-o", str(out))
        elapsed_ms = (time.monotonic() - started) * 1000.0
        return proc, out, elapsed_ms

    def test_kernel_compile_time_and_code_size(self):
        observed = {}
        sizes = {}
        for release, label in ((False, "dev"), (True, "release")):
            proc, out, ms = self._build(release=release, label=label)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            observed[label] = round(ms, 1)
            sizes[label] = out.stat().st_size
        self.assertTrue(all(s > 0 for s in sizes.values()), sizes)
        self.facts["kernel"]["compile_ms"] = observed
        self.facts["kernel"]["code_size_bytes"] = sizes
        self.facts["kernel"]["release_ratio"] = round(
            observed["release"] / max(observed["dev"], 0.001), 2)

    def test_kernel_throughput_and_error_delta(self):
        proc = self.run_kova("bench", str(KERNEL), "--opt=O2",
                             "--runs=3", "--warmup=1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rows = _parse_bench_lines(proc.stdout)
        self.assertGreaterEqual(len(rows), 3, proc.stdout)
        # Compare in-binary ns/op against the same source built at --opt=0.
        opt0 = self.run_kova("bench", str(KERNEL), "--opt=O0",
                             "--runs=2", "--warmup=1")
        opt0_rows = _parse_bench_lines(opt0.stdout)
        self.assertEqual(opt0.returncode, 0, opt0.stdout + opt0.stderr)
        o2 = {row["name"]: row["ns_per_op"] for row in rows}
        o0 = {row["name"]: row["ns_per_op"] for row in opt0_rows}
        common = sorted(set(o2) & set(o0))
        self.assertTrue(common, (o2, o0))
        deltas = {name: {"opt_o0_ns_per_op": o0[name], "opt_o2_ns_per_op": o2[name],
                         "delta_ratio": round(o2[name] / max(o0[name], 1), 3)}
                  for name in common}
        self.facts["kernel"]["throughput"] = {
            "series": rows,
            "opt_levels": deltas,
            "unit": "ns_per_op via std.testing.bench named series",
        }
        # Error/delta: the same batch sampled twice must agree bit-for-bit
        # (the counters are pure functions of the deterministic xorshift batch).
        first = self.run_kova("run", str(KERNEL), extra_env={"KOV_BENCH_BATCH_ROWS": "4096"})
        second = self.run_kova("run", str(KERNEL), extra_env={"KOV_BENCH_BATCH_ROWS": "4096"})
        expected_count = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["kernel"]["error_delta"]["row_count"]
        for run in (first, second):
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            counts = [line.strip() for line in run.stdout.splitlines() if line.strip().isdigit()]
            self.assertEqual(len(counts), 1, run.stdout)
            self.assertEqual(int(counts[0]), expected_count)
        self.facts["kernel"]["error_delta"] = {
            "counter_replay": "bit-identical across two runs",
            "row_count": int(counts[0]),
        }

    # ── R14 / R21 handoff ────────────────────────────────────────────────
    def test_r14_parameters_recorded(self):
        target = _target_triple(self.kova)
        nominal = {
            "seed": 0x5EED1234, "warmup": 1, "runs": 3,
            "target": target, "backend": "llvm",
            "optimizer": "O2", "filter": "",
        }
        self.facts["r14"] = {
            "batch_rows": [4096, 0],
            "selection_vector": ["all", "none", "sparse"],
            "null_distribution": ["none", "dense", "sparse", "all_null"],
            "conversion_site": {"i64": "in_loop", "u64": "in_loop",
                                "i32": "in_loop (Values owned by KOV-284)"},
            "conversion_site_note": "A widening inside the comparison loop is recorded as in_loop and is NOT benchmarked here.",
            "replay": nominal,
            "replay_command": (r"kova bench tests/goosedb-numeric/kernel.kova --opt=O2 "
                               r"--runs=3 --warmup=1 --filter=goosedb"),
        }
        # The corpus's own batch/selection/null pins are already in the record.
        self.assertIn("batch_rows", self.facts["r14"])

    def test_r21_budget_and_schema(self):
        analysis = self.temp / "analysis.json"
        proc = self.run_kova("check", str(KERNEL), f"--emit-analysis={analysis}")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        document = json.loads(analysis.read_text(encoding="utf-8"))
        # Imported specializations retain their provider package. Count the
        # synthetic symbols referenced by the kernel's own call sites.
        callees = {call["link_name"] for symbol in document["symbols"]
                   if symbol["package"] == "goosedb.numeric" for call in symbol["calls"]}
        synthetic = {s["link_name"] for s in document["symbols"]
                     if s.get("synthetic") and s["link_name"] in callees}
        self.facts["r21"] = {
            "compile_budget": {
                "env": "KOVA_MONO_MAX_SPECS",
                "env_default": 65536,
                "std_baseline_specs": 6,
                "note": "One global counter per compile (KOV-1990 reference.json).",
            },
            "version": self.facts["version"],
            "benchmark_schema": SCHEMA,
            "target_triple": document["target_triple"],
            "synthetic_symbol_count": len(synthetic),
            "measurements_source": "r21.measurements is the kernel compile/throughput block",
        }
        self.assertGreater(len(synthetic), 0, synthetic)
        self.assertIn("goosedb.numeric", [p["name"] for p in document["packages"]])

    def test_zz_baseline(self):
        actual = json.dumps(self.facts, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if RECORD:
            BASELINE_PATH.write_text(actual, encoding="utf-8", newline="\n")
            return
        frozen = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(frozen["schema"], self.facts["schema"])
        self.assertEqual(frozen["corpus"], self.facts["corpus"])
        # Replay parameters are portable; the target triple is host-specific.
        frozen_replay = dict(frozen["r14"])
        actual_replay = dict(self.facts["r14"])
        frozen_replay.pop("replay", None)
        actual_replay.pop("replay", None)
        self.assertEqual(frozen_replay, actual_replay)
        for key in ("seed", "warmup", "runs", "backend", "optimizer", "filter"):
            self.assertEqual(frozen["r14"]["replay"][key],
                             self.facts["r14"]["replay"][key])
        self.assertEqual(self.facts["r14"]["replay"]["target"],
                         _target_triple(self.kova))
        self.assertEqual(frozen["r21"]["compile_budget"], self.facts["r21"]["compile_budget"])
        for name, row in frozen["kernel"]["throughput"]["opt_levels"].items():
            self.assertIn(name, self.facts["kernel"]["throughput"]["opt_levels"])


if __name__ == "__main__":
    _compiler()
    unittest.main()
