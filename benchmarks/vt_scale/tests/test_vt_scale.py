"""Offline report checks and an integration smoke with the selected compiler."""

import asyncio
import copy
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import compare
import run
import validate as vt
from loadgen.echo import FRAME, exchange


def fixture(rounds=1):
    # Synthetic test data stays in memory. No round is emitted by the runner.
    profiles = ["kova", "go"]
    plan = {"rounds": rounds, "warmups": 0, "profiles": profiles, "preset": "smoke"}
    cfg = {
        "size": 3,
        "workers": 2,
        "producers": 0,
        "shards": 0,
        "mode": "ws",
        "policy": "default",
        "requests": 1,
        "payload_bytes": 0,
        "channel_capacity": 0,
    }
    rows = {
        p: {
            "status": "ok",
            "implementation": p,
            "binary_sha256": "a" * 64,
            "raw_rounds": [],
        }
        for p in profiles
    }
    for i, p in enumerate(vt.schedule(profiles, rounds)):
        elapsed = 400 if p == "kova" else 200
        rows[p]["raw_rounds"].append(
            vt.parse_round("S1", cfg, f"result {elapsed} 3 6 0\n", 400, 0, i)
        )
    tools = {p: {"version": "test", "flags": [], "sha256": "a" * 64} for p in profiles}
    tools["kova"]["runtime_archives"] = {"runtime.a": "b" * 64}
    host = {
        "os": "test",
        "arch": "test",
        "cpu": "test",
        "affinity": [0, 1],
        "logical_cpus": 2,
        "physical_cpus": 2,
        "memory_bytes": 1024,
        "fd_limit": 1024,
        "address_space_limit": -1,
        "rss_method": "test",
    }
    return {
        "suite": "vt_scale",
        "schema_version": 1,
        "revision": "1" * 40,
        "dirty": False,
        "tools": tools,
        "plan": plan,
        "host": host,
        "cases": [{"workload": "S1", "configuration": cfg, "results": rows}],
    }


class ReportTests(unittest.TestCase):
    def test_schema(self):
        report = vt.validate(fixture())
        for key in ("schema_version", "revision", "host", "tools", "plan", "cases"):
            corrupt = copy.deepcopy(report)
            del corrupt[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                vt.validate(corrupt)
        for key, value in (("schema_version", 2), ("dirty", 1), ("cases", [])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                vt.validate(dict(report, **{key: value}))

    def test_reject_unmatched_work(self):
        for key, value in (
            ("workers", 33),
            ("shards", 1),
            ("producers", 2),
            ("policy", "custom"),
            ("requests", 2),
        ):
            report = fixture(6)
            report["cases"][0]["configuration"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare.compare(report)
        report = fixture()
        report["cases"] *= 2
        with self.assertRaisesRegex(ValueError, "duplicate"):
            vt.validate(report)

    def test_round_integrity(self):
        for field, key, value in [
            ("verification", "checksum", 7),
            ("verification", "sha256", "0" * 64),
            ("verification", "completed", 2),
            ("verification", "valid", False),
            ("verification", "failures", 1),
            ("metrics", "peak_rss_bytes", 0),
            ("metrics", "operations_per_second", 0.01),
            ("metrics", "elapsed_ns", float("nan")),
        ]:
            data = fixture()
            data["cases"][0]["results"]["go"]["raw_rounds"][0][field][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                vt.validate(data)

    def test_raw_samples_and_teardown(self):
        cfg = {"requests": 1, "size": 3}
        r = vt.parse_round("L1", cfg, "result 123 3 6\n7\n2\n3\n", 300, 0, 0)
        self.assertEqual(
            [r["metrics"][k] for k in ("p50_ns", "p99_ns", "p999_ns")], [3, 7, 7]
        )
        s = vt.parse_round("S2", cfg, "result 123 3 6 77", 300, 0, 0)
        self.assertEqual(s["metrics"]["bytes_per_live_task"], 100)
        for w, payload in (
            ("S2", "result 123 3 6 200"),
            ("S1", "result 123 2 6 0"),
            ("L1", "result 123 3 6\n7\n2"),
            ("W1", "result 123 3 6 1"),
        ):
            with self.assertRaises(ValueError):
                vt.parse_round(w, cfg, payload, 300, 0, 0)

    def test_order_and_claims(self):
        self.assertEqual(vt.schedule(["kova", "go"], 2), ["kova", "go", "go", "kova"])
        with self.assertRaises(ValueError):
            vt.schedule(["go", "go"], 2)
        row = compare.compare(fixture(5))["cases"][0]
        self.assertEqual(row["status"], "Inconclusive")
        self.assertNotIn("operations_per_second", row)
        data = fixture(6)
        row = compare.compare(data)["cases"][0]
        self.assertEqual(row["status"], "Pass")
        self.assertEqual(row["operations_per_second"]["right_over_left"], [2.0] * 6)
        data["cases"][0]["results"]["go"]["raw_rounds"][1]["position"] = 3
        with self.assertRaisesRegex(ValueError, "ABBA"):
            compare.compare(data)

    def test_missing_toolchains_are_skips(self):
        cfg = fixture()["cases"][0]["configuration"]
        report = {
            "plan": {"profiles": ["go", "rust"], "warmups": 1, "rounds": 6},
            "host": {},
            "tools": {},
        }
        with (
            mock.patch("run.shutil.which", return_value=None),
            redirect_stderr(io.StringIO()),
        ):
            case = run.run_case(report, None, "S1", cfg)
        for result in case["results"].values():
            self.assertEqual(result["status"], "skipped")
            self.assertIn("missing_toolchain", result["reason"])
            self.assertEqual(result["raw_rounds"], [])

    def test_gates_and_limits(self):
        cfg = fixture()["cases"][0]["configuration"]
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(run, "STD", Path(d) / "std"),
        ):
            for w in run.FEATURES:
                with self.assertRaisesRegex(run.Skip, "feature_unavailable"):
                    run.preflight("kova", w, cfg, {})
            with self.assertRaisesRegex(run.Skip, "resource_limit"):
                run.preflight("kova", "I1", cfg, {"fd_limit": 20})
            with (
                mock.patch.object(run, "memory_available", return_value=0),
                self.assertRaisesRegex(run.Skip, "resource_limit"),
            ):
                run.preflight("kova", "S2", cfg, {})

    def test_matrix(self):
        args = SimpleNamespace(
            preset="full",
            workloads=run.WORKLOADS,
            sizes=None,
            connections=None,
            workers=4,
            requests=4,
            worker_grid=None,
            producer_grid=None,
        )
        cases = list(run.configurations(args))
        for w, field, values in (
            ("S1", "size", [100000, 500000, 1000000]),
            ("S2", "size", [100000, 500000, 1000000]),
            ("I1", "size", [1000, 5000, 10000]),
            ("I2", "size", [1000, 5000, 10000]),
            ("W1", "workers", [1, 2, 4, 8, 16, 32]),
            ("M1", "producers", [1, 2, 4, 8, 16, 32]),
            ("M2", "producers", [1, 2, 4, 8, 16, 32]),
        ):
            self.assertEqual([cfg[field] for name, cfg in cases if name == w], values)
        self.assertEqual(
            [(c["mode"], c["workers"]) for w, c in cases if w == "T1"],
            [("ws", 4), ("tpc", 4)],
        )

    def test_bad_echo_rejected(self):
        async def corrupt():
            reader = asyncio.StreamReader()
            reader.feed_data(FRAME + b"0" * 32)
            writer = mock.Mock(drain=mock.AsyncMock())
            await exchange((reader, writer), 1, False)

        with self.assertRaisesRegex(ValueError, "echo mismatch"):
            asyncio.run(corrupt())


class SmokeTests(unittest.TestCase):
    def test_child_rss_excludes_python_parent(self):
        cfg = fixture()["cases"][0]["configuration"]
        with tempfile.TemporaryDirectory() as d:
            binary = Path(d) / "tiny"
            binary.write_text("#!/bin/sh\necho 'result 100 3 6 0'\n", encoding="utf-8")
            binary.chmod(0o700)
            launcher = run.build_launcher(Path(d), {})
            # Fault in the pages and keep them live across the launch.
            parent = b"x" * (64 * 1024**2)
            result = run.measure(binary, "S1", cfg, 0, launcher)
            self.assertLess(result["metrics"]["peak_rss_bytes"], len(parent) // 2)

    def test_policy_callback_mismatch_is_a_failure(self):
        cfg = fixture()["cases"][0]["configuration"]
        with tempfile.TemporaryDirectory() as d:
            launcher = run.build_launcher(Path(d), {})
            binary = Path(d) / "policy"
            run.compile_binary(
                [
                    "cc",
                    "-std=c11",
                    "-I",
                    HERE / "tests/policy_stub",
                    HERE / "probes/policy.c",
                    "-o",
                    binary,
                ],
                binary,
            )
            for mode in ("custom", "batch"):
                with self.subTest(mode=mode), self.assertRaisesRegex(
                    RuntimeError, "probe exited 4"
                ):
                    run.measure(binary, "P1", dict(cfg, policy=mode), 0, launcher)
            with mock.patch.dict(os.environ, VT_TEST_UNSUPPORTED="1"):
                with self.assertRaisesRegex(run.Skip, "feature_unavailable"):
                    run.measure(binary, "P1", dict(cfg, policy="custom"), 0, launcher)

    @unittest.skipUnless(run.BIN.is_file(), "set KOVA_BIN for native smoke")
    def test_native_workloads(self):
        required = {"S1", "S2", "L1", "W1", "M1", "M2", "I1", "I2"}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "smoke.json"
            result = subprocess.run(
                [
                    sys.executable,
                    HERE / "run.py",
                    "--preset",
                    "smoke",
                    "-o",
                    path,
                    "--workloads",
                    ",".join(sorted(required)),
                ],
                cwd=d,
                env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                check=False,
                capture_output=True,
                timeout=300,
            )
            self.assertEqual(
                result.returncode, 0, result.stderr.decode("utf-8", "replace")[-3000:]
            )
            self.assertNotIn(b"\r", path.read_bytes())
            report = vt.read(path)
        seen = set()
        for case in report["cases"]:
            if case["configuration"]["shards"]:
                continue
            row = case["results"]["kova"]
            self.assertEqual(row["status"], "ok", row.get("reason"))
            self.assertTrue(row["raw_rounds"][0]["verification"]["valid"])
            seen.add(case["workload"])
        self.assertEqual(seen, required)


if __name__ == "__main__":
    unittest.main()
