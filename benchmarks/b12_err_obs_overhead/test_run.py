"""Unit tests for the B12 driver without running compiled benchmarks."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import http.server
import threading
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


SUITE = Path(__file__).resolve().parent
sys.path.insert(0, str(SUITE))

import run  # noqa: E402


def provenance():
    return {
        "git_head_sha": "a" * 40,
        "git_dirty": False,
        "kova_sha256": "b" * 64,
        "libkeel_rt_sha256": "c" * 64,
        "platform": "test-platform",
        "cpu": "test-cpu",
        "logical_cpus": 8,
        "memory_bytes": 16 * 1024**3,
        "rounds": 2,
        "warmup": 1,
        "smoke": False,
        "timestamp_utc": "2026-01-01T00:00:00.000000+00:00",
        "toolchains": {
            "go": "go test",
            "rustc": "rustc test",
            "clang": "clang test",
            "openssl": "openssl test",
            "python": "test",
        },
        "suite_sha256": "d" * 64,
        "load_average_start": [1.0, 2.0, 3.0],
    }


def configuration():
    return {
        "measured_rounds": 2,
        "warmup_rounds": 1,
        "smoke": False,
        "error_calls": 100,
        "error_rates": list(run.ERROR_RATES),
        "error_profiles": list(run.ERROR_PROFILES),
        "http_requests": 100,
        "http_connections": run.HTTP_CONNECTIONS,
        "http_profiles": list(run.HTTP_PROFILES),
        "http_warmup_requests_per_connection": run.HTTP_WARMUP_PER_CONNECTION,
    }


def error_samples():
    samples = []
    for rate in run.ERROR_RATES:
        ok, errors = run.expected_counts(100, rate)
        checksum = run.expected_checksum(100, rate)
        for profile in run.ERROR_PROFILES:
            for round_index, elapsed in ((1, 1000), (2, 1400)):
                samples.append({
                    "profile": profile,
                    "rate": rate,
                    "round": round_index,
                    "calls": 100,
                    "ok": ok,
                    "err": errors,
                    "checksum": checksum,
                    "elapsed_ns": elapsed,
                    "ns_per_call": elapsed / 100,
                    "wall_ns": elapsed + 5000,
                    "wall_ms": (elapsed + 5000) / 1e6,
                    "peak_rss_bytes": 1024 * 1024,
                })
    return samples


def http_samples():
    expected_live = 100 + 1 + run.HTTP_CONNECTIONS * run.HTTP_WARMUP_PER_CONNECTION
    values = {
        "off": (1000.0, 100, 200, 250, 1.0),
        "stub_idle": (1200.0, 120, 220, 300, 1.2),
        "live_obsd": (1100.0, 110, 210, 280, 1.1),
    }
    samples = []
    for profile, (qps, p50, p99, p999, rss_factor) in values.items():
        for round_index, scale in ((1, 1.0), (2, 2.0)):
            samples.append({
                "profile": profile,
                "round": round_index,
                "requests": 100,
                "workers": run.HTTP_CONNECTIONS,
                "qps": qps * scale,
                "elapsed_ns": int(100 * 1e9 / (qps * scale)),
                "elapsed_ms": 100 * 1000 / qps / scale,
                "p50_ns": p50 * 1000 * scale,
                "p99_ns": p99 * 1000 * scale,
                "p999_ns": p999 * 1000 * scale,
                "max_ns": p999 * 1100 * scale,
                "errors": 0,
                "new_connections": 0,
                "server_peak_rss_bytes": 4 * 1024**2 * rss_factor * scale,
                "observed_events": expected_live if profile == "live_obsd" else 0,
                "poll_requests": 10 * round_index if profile == "live_obsd" else 0,
                "control_mode": (
                    "mtls" if profile == "live_obsd"
                    else "stub_inactive" if profile == "stub_idle"
                    else "disabled"
                ),
            })
    return samples


def make_fixture():
    return run.make_report(
        provenance(),
        configuration(),
        error_samples(),
        http_samples(),
    )


class MissingToolchainTests(unittest.TestCase):
    def test_python_loadgen_without_go(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if b"000000" in body:
                    status, response = 400, b"invalid order"
                else:
                    order = json.loads(body)
                    response = json.dumps({"id": order["id"], "sku": order["sku"],
                                           "total": order["qty"] * order["unit"]},
                                          separators=(",", ":")).encode()
                    status = 201
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = run.run_loadgen(None, server.server_port, 64, dict(PATH="/nonexistent"))
            self.assertEqual(result["requests"], 64)
            self.assertEqual(result["new_connections"], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_missing_go_skips_baseline_and_reports_remaining_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            def which(name, path=None):
                return None if str(name) == "go" else "/available/tool"
            with patch.object(run.shutil, "which", side_effect=which), patch.object(run, "command") as command:
                binaries = run.build_error_programs(Path("/kova"), work, {"PATH": "/test"})
            self.assertNotIn("go", binaries)
            self.assertIn("keel-o3", binaries)
            self.assertFalse(any(call.args[0][0] == "go" for call in command.call_args_list))
            config = configuration()
            config["error_profiles"] = list(binaries)
            samples = [sample for sample in error_samples() if sample["profile"] in binaries]
            report = run.make_report(provenance(), config, samples, http_samples())
            run.publish_reports(report, work)
            run.verify_sync(work)
            self.assertTrue((work / "results.json").stat().st_size)
            self.assertTrue((work / "results.md").stat().st_size)
            self.assertNotIn("go", report["metrics"]["error_hot_path"]["0"])


class CliTests(unittest.TestCase):
    def test_smoke_and_full_configurations(self):
        with tempfile.TemporaryDirectory() as directory:
            smoke = run.parse_args(["--smoke", "--out-dir", directory])
            self.assertTrue(smoke.smoke)
            smoke_config = run.configuration_for(smoke)
            self.assertEqual(smoke_config["measured_rounds"], 1)
            self.assertEqual(smoke_config["warmup_rounds"], 1)
            self.assertEqual(smoke_config["error_calls"], run.SMOKE_ERROR_CALLS)
            self.assertEqual(smoke_config["http_requests"], run.SMOKE_HTTP_REQUESTS)

        full = run.parse_args(["--rounds", "4"])
        full_config = run.configuration_for(full)
        self.assertEqual(full_config["measured_rounds"], 4)
        self.assertEqual(full_config["warmup_rounds"], 1)
        self.assertEqual(full_config["error_calls"], run.FULL_ERROR_CALLS)
        self.assertEqual(full_config["http_requests"], run.FULL_HTTP_REQUESTS)

    def test_round_and_mode_validation(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run.parse_args(["--rounds", "0"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run.parse_args(["--smoke", "--verify-sync"])


class DeterministicWorkloadTests(unittest.TestCase):
    def test_closed_form_matches_direct_loop(self):
        for calls in (0, 1, 99, 100, 137, 1000):
            for rate in run.ERROR_RATES:
                direct_ok = 0
                direct_err = 0
                direct_sum = 0
                for index in range(calls):
                    if index % 100 < rate:
                        direct_err += 1
                        direct_sum += 1
                    else:
                        direct_ok += 1
                        direct_sum += index * 3 + 7
                self.assertEqual(
                    run.expected_counts(calls, rate),
                    (direct_ok, direct_err),
                )
                self.assertEqual(run.expected_checksum(calls, rate), direct_sum)

    def test_smoke_reference_checksum(self):
        self.assertEqual(run.expected_counts(200_000, 10), (180_000, 20_000))
        self.assertEqual(run.expected_checksum(200_000, 10), 54_003_710_000)

    def test_error_line_parser(self):
        parsed = run.parse_error_line(
            "calls=10 rate=10 ok=9 err=1 checksum=28 elapsed_ns=123\n"
        )
        self.assertEqual(parsed["checksum"], 28)
        with self.assertRaises(ValueError):
            run.parse_error_line("calls=10 rate=10 ok=9 err=1 checksum=28\n")
        with self.assertRaises(ValueError):
            run.parse_error_line(
                "calls=10 rate=10 ok=9 err=1 checksum=28 elapsed_ns=0\n"
            )

    def test_frame_crc_round_trip_and_tamper(self):
        frame = run.encode_frame(7, b"payload", flags=3, request_id=19)
        decoded = run.decode_frame(frame)
        self.assertEqual(
            (decoded.opcode, decoded.flags, decoded.request_id, decoded.payload),
            (7, 3, 19, b"payload"),
        )
        damaged = bytearray(frame)
        damaged[-1] ^= 1
        with self.assertRaisesRegex(ValueError, "CRC"):
            run.decode_frame(bytes(damaged))


class ArtifactTests(unittest.TestCase):
    def test_runtime_archive_prefers_installed_lib(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            compiler_dir = prefix / "bin"
            library_dir = prefix / "lib"
            compiler_dir.mkdir()
            library_dir.mkdir()
            kova = compiler_dir / "kova"
            kova.write_bytes(b"compiler")
            adjacent = compiler_dir / "libkeel_rt.a"
            installed = library_dir / "libkeel_rt.a"
            adjacent.write_bytes(b"adjacent")
            installed.write_bytes(b"installed")
            self.assertEqual(run.runtime_archive(kova), installed.resolve())


class DeltaTests(unittest.TestCase):
    def test_signed_percentage_delta(self):
        self.assertEqual(run.percent_delta(120, 100), 20.0)
        self.assertEqual(run.percent_delta(80, 100), -20.0)
        with self.assertRaises(ValueError):
            run.percent_delta(1, 0)

    def test_report_deltas_are_exact_from_medians(self):
        report = make_fixture()
        deltas = report["deltas_vs_obs_off"]
        self.assertEqual(deltas["stub_idle"]["qps"]["delta_pct"], 20.0)
        self.assertAlmostEqual(
            deltas["stub_idle"]["p50_ns"]["delta_pct"],
            (120 - 100) * 100 / 100,
        )
        self.assertAlmostEqual(
            deltas["stub_idle"]["server_peak_rss_bytes"]["delta_pct"],
            (120 - 100) * 100 / 100,
        )
        self.assertAlmostEqual(
            deltas["live_obsd"]["server_peak_rss_bytes"]["delta_pct"],
            (110 - 100) * 100 / 100,
        )
        self.assertEqual(deltas["off"]["qps"]["delta_pct"], 0.0)
        for profile in run.HTTP_PROFILES:
            for metric in run.DELTA_METRICS:
                stats = report["metrics"]["observability"][profile]["metrics"][metric]
                self.assertEqual(
                    set(stats),
                    {"median", "min", "max", "rounds"},
                )

    def test_error_metrics_use_required_stat_shape(self):
        report = make_fixture()
        metrics = report["metrics"]["error_hot_path"]["10"]["keel-o3"]["metrics"]
        for key in ("ns_per_call", "wall_ms", "peak_rss_bytes"):
            self.assertEqual(
                set(metrics[key]),
                {"median", "min", "max", "rounds"},
            )
        self.assertEqual(
            report["verification"]["error_chain"]["rates"]["10"]["checksum"],
            run.expected_checksum(100, 10),
        )


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.json_path = self.directory / "results.json"
        self.md_path = self.directory / "results.md"
        self.report = make_fixture()

    def verify(self, expected_status, message):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = run.main([
                "--verify-sync", "--out-dir", str(self.directory)
            ])
        self.assertEqual(status, expected_status)
        self.assertIn(message, output.getvalue())

    def write_json(self, report):
        self.json_path.write_text(json.dumps(report, indent=2) + "\n")

    def test_atomic_publication_embeds_exact_provenance_and_hash(self):
        run.publish_reports(self.report, self.directory)
        data = self.json_path.read_bytes()
        markdown = self.md_path.read_text()
        digest = hashlib.sha256(data).hexdigest()
        self.assertIn(f"Report JSON SHA-256 `{digest}`", markdown)
        match = run.PROVENANCE_PATTERN.search(markdown)
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(match[1]), self.report["provenance"])
        self.assertEqual(match[2], digest)
        self.assertIn("+20.00%", markdown)
        self.assertEqual(
            {path.name for path in self.directory.iterdir()},
            {"results.json", "results.md"},
        )
        self.verify(0, "in sync")

    def test_non_provenance_tamper_and_provenance_tamper_are_rejected(self):
        run.publish_reports(self.report, self.directory)
        changed = json.loads(json.dumps(self.report))
        changed["configuration"]["error_calls"] = 101
        self.write_json(changed)
        self.verify(1, "different measurement runs")

        changed = json.loads(json.dumps(self.report))
        changed["provenance"]["git_head_sha"] = "e" * 40
        self.write_json(changed)
        self.verify(1, "disagree on provenance")

    def test_markdown_table_tamper_is_rejected(self):
        run.publish_reports(self.report, self.directory)
        markdown = self.md_path.read_text()
        original_cell = "| Keel -O3 | 12.000 |"
        self.assertIn(original_cell, markdown)
        self.md_path.write_text(
            markdown.replace(original_cell, "| Keel -O3 | 12.001 |", 1)
        )
        self.verify(1, "not the deterministic rendering")

    def test_missing_provenance_key_is_rejected(self):
        run.publish_reports(self.report, self.directory)
        changed = json.loads(json.dumps(self.report))
        del changed["provenance"]["toolchains"]
        self.write_json(changed)
        self.verify(1, "lacks toolchains")

    def test_failed_markdown_rename_restores_previous_report(self):
        run.publish_reports(self.report, self.directory)
        original = self.json_path.read_bytes(), self.md_path.read_bytes()
        replace = Path.replace

        def fail_markdown(path, destination):
            if destination == self.md_path:
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_dev, self.directory.stat().st_dev)
                raise OSError("injected Markdown rename failure")
            return replace(path, destination)

        changed = json.loads(json.dumps(self.report))
        changed["configuration"]["measured_rounds"] = 3
        with patch.object(Path, "replace", fail_markdown), self.assertRaisesRegex(
            OSError, "injected"
        ):
            run.publish_reports(changed, self.directory)
        self.assertEqual(
            (self.json_path.read_bytes(), self.md_path.read_bytes()),
            original,
        )
        self.assertEqual(
            {path.name for path in self.directory.iterdir()},
            {"results.json", "results.md"},
        )
        self.verify(0, "in sync")

    def test_interrupted_markdown_rename_restores_previous_report(self):
        run.publish_reports(self.report, self.directory)
        original = self.json_path.read_bytes(), self.md_path.read_bytes()
        replace = Path.replace

        def interrupt_markdown(path, destination):
            if destination == self.md_path:
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_dev, self.directory.stat().st_dev)
                raise KeyboardInterrupt
            return replace(path, destination)

        changed = json.loads(json.dumps(self.report))
        changed["configuration"]["measured_rounds"] = 3
        with patch.object(Path, "replace", interrupt_markdown), self.assertRaises(
            KeyboardInterrupt
        ):
            run.publish_reports(changed, self.directory)
        self.assertEqual(
            (self.json_path.read_bytes(), self.md_path.read_bytes()),
            original,
        )
        self.assertEqual(
            {path.name for path in self.directory.iterdir()},
            {"results.json", "results.md"},
        )
        self.verify(0, "in sync")


if __name__ == "__main__":
    unittest.main()
