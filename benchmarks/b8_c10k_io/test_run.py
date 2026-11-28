import contextlib
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from . import run


class CliTest(unittest.TestCase):
    def test_defaults_and_smoke_override(self):
        defaults = run.parse_args([])
        self.assertEqual(defaults.rounds, 3)
        self.assertEqual(defaults.out_dir, run.SUITE)
        self.assertIsNone(defaults.keelc)
        self.assertFalse(defaults.smoke)
        self.assertFalse(defaults.verify_sync)
        self.assertEqual(defaults.io_backends, "auto")
        args = run.parse_args([
            "--keelc", "/tmp/keelc", "--rounds", "9", "--smoke",
            "--verify-sync", "--out-dir", "/tmp/b8",
        ])
        self.assertEqual(args.keelc, Path("/tmp/keelc"))
        self.assertEqual(args.out_dir, Path("/tmp/b8"))
        self.assertEqual(args.rounds, 1)
        self.assertTrue(args.smoke)
        self.assertTrue(args.verify_sync)

    def test_io_backend_mode(self):
        self.assertEqual(run.parse_args(["--io-backends", "epoll,io_uring"]).io_backends, "epoll,io_uring")
        self.assertEqual(run.parse_args(["--io-backends", "kqueue"]).io_backends, "kqueue")
        for value in ("", "invalid", "auto,epoll", "epoll,epoll", "io_uring,"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run.parse_args(["--io-backends", value])

    def test_invalid_round_count(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            run.parse_args(["--rounds", "0"])
        self.assertEqual(raised.exception.code, 2)

    def test_lower_kernel_fd_cap(self):
        with (
            patch.object(run.platform, "system", return_value="Darwin"),
            patch.object(run, "value", return_value="2048"),
            patch.object(run.resource, "getrlimit", side_effect=[(256, 50000), (2048, 50000)]),
            patch.object(run.resource, "setrlimit") as set_limit,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            budget = run.descriptor_budget()
        set_limit.assert_called_once_with(run.resource.RLIMIT_NOFILE, (2048, 50000))
        self.assertEqual(budget["max_supported_connections"], 2048 - run.FD_RESERVE)
        self.assertIn("2048", stderr.getvalue())

    def test_linux_unlimited_hard_cap(self):
        unlimited = run.resource.RLIM_INFINITY
        with (
            patch.object(Path, "read_text", return_value="1048576"),
            patch.object(run.resource, "getrlimit", side_effect=[(256, unlimited), (32768, unlimited)]),
            patch.object(run.resource, "setrlimit") as set_limit,
        ):
            budget = run.descriptor_budget("Linux")
        set_limit.assert_called_once_with(run.resource.RLIMIT_NOFILE, (32768, unlimited))
        self.assertIsNone(budget["hard"])
        self.assertEqual(budget["max_supported_connections"], 32768 - run.FD_RESERVE)


class PortabilityTest(unittest.TestCase):
    def test_go_targets_and_rss_units(self):
        for system, machine, go_arch, time_output, expected_rss in (
            ("Darwin", "arm64", "arm64", "   4096 maximum resident set size\n", 4096),
            ("Linux", "x86_64", "amd64", "b8_peak_rss_kib 4096\n", 4096 * 1024),
            ("Linux", "aarch64", "arm64", "b8_peak_rss_kib 1\n", 1024),
        ):
            with self.subTest(system=system, machine=machine), patch.object(
                run.platform, "machine", return_value=machine,
            ):
                env = run.environment(Path("/tmp"), 1, system)
                self.assertEqual((env["GOOS"], env["GOARCH"]), (system.lower(), go_arch))
                self.assertEqual(run.rss_bytes(time_output, system), expected_rss)

    def test_linux_build_uses_portable_spawn_and_http_baselines(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(run, "command") as command:
            work = Path(temporary)
            binaries, loadgen = run.build(work, {}, Path("/tmp/keelc"), "Linux")
        self.assertEqual(loadgen.name, "loadgen")
        self.assertCountEqual(
            binaries,
            [(profile, "spawn") for profile in run.PROFILES] + [("keel-o3", "server"), ("go", "server")],
        )
        self.assertFalse(any("-D_DARWIN_C_SOURCE" in call.args[0] for call in command.call_args_list))


class FileBackendTest(unittest.TestCase):
    def compare(self, system, mode="auto", *, io_uring_available=True):
        args = run.parse_args(["--smoke", "--io-backends", mode])
        calls = []

        def command(argv, *, cwd, env, **kwargs):
            if argv[0] == "clang":
                self.assertIn(run.SUITE / "c/file_io.c", argv)
                self.assertIn(cwd / "libkeel_rt.a", argv)
                self.assertNotIn("-luring", argv)
                return "", ""
            self.assertEqual(argv[0], cwd / "file_io")
            self.assertEqual(env["TEST_SENTINEL"], "keep")
            setting = env["KEEL_IO_URING"]
            calls.append((argv[1], setting))
            if system == "Darwin":
                selected = "kqueue"
            else:
                selected = "io_uring" if setting == "1" and io_uring_available else "epoll"
            if argv[1] == "--probe":
                return selected + "\n", ""
            self.assertEqual(argv[1].stat().st_size, run.FILE_BLOCKS * run.FILE_BLOCK_BYTES)
            self.assertEqual(argv[2], str(run.SMOKE_FILE_READS))
            return f"file {selected} 1024 1000000 534773760\n", ""

        with (
            tempfile.TemporaryDirectory() as temporary,
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(run, "command", side_effect=command) as send,
        ):
            work = Path(temporary)
            env = {"TEST_SENTINEL": "keep", "KEEL_IO_URING": "inherited"}
            config, metrics = run.file_comparison(args, work, env, work / "libkeel_rt.a", system)
            self.assertEqual(env["KEEL_IO_URING"], "inherited")
        return config, metrics, [(str(arg), setting) for arg, setting in calls], send.call_count

    def test_linux_measures_both_backends_with_environment_and_excludes_warmups(self):
        for mode in ("auto", "epoll,io_uring"):
            with self.subTest(mode=mode):
                config, metrics, calls, total = self.compare("Linux", mode)
                self.assertEqual(config["requested_backends"], ["epoll", "io_uring"])
                self.assertEqual(config["backends"]["kqueue"]["status"], "skipped")
                self.assertEqual(calls[:2], [("--probe", "0"), ("--probe", "1")])
                self.assertEqual([setting for _, setting in calls[2:]], ["0", "1", "0", "1"])
                self.assertEqual(total, 7)
                for backend, setting in (("epoll", "0"), ("io_uring", "1")):
                    self.assertEqual(config["backends"][backend], {
                        "status": "ok", "selected_backend": backend, "environment": {"KEEL_IO_URING": setting},
                    })
                    samples = metrics[backend]["rounds"]
                    self.assertEqual(len(samples), 1)
                    self.assertEqual(samples[0]["backend"], backend)
                    self.assertEqual(samples[0]["checksum"], 534773760)
                    self.assertEqual(metrics[backend]["median"]["mib_per_second"], 4000)

    def test_linux_probe_detects_fallback_before_measuring(self):
        config, metrics, calls, total = self.compare("Linux", io_uring_available=False)
        self.assertEqual(calls[:2], [("--probe", "0"), ("--probe", "1")])
        self.assertEqual([setting for _, setting in calls[2:]], ["0", "0"])
        self.assertEqual(total, 5)
        self.assertEqual(list(metrics), ["epoll"])
        fallback = config["backends"]["io_uring"]
        self.assertEqual(fallback["status"], "skipped")
        self.assertEqual(fallback["selected_backend"], "epoll")
        self.assertIn("kernel operations", fallback["reason"])

    def test_darwin_uses_kqueue_and_skips_linux_backends(self):
        config, metrics, calls, _ = self.compare("Darwin")
        self.assertEqual(config["requested_backends"], ["kqueue"])
        self.assertEqual(list(metrics), ["kqueue"])
        self.assertEqual([setting for _, setting in calls], ["0", "0", "0"])
        for backend in ("epoll", "io_uring"):
            self.assertEqual(config["backends"][backend]["status"], "skipped")
            self.assertIn("not applicable on Darwin", config["backends"][backend]["reason"])
        _, metrics, calls, total = self.compare("Darwin", "epoll,io_uring")
        self.assertEqual(metrics, {})
        self.assertEqual(calls, [])
        self.assertEqual(total, 0)

    def test_measured_backend_and_checksum_are_validated(self):
        for output, error in (
            ("file epoll 1024 1000000 534773760", "selected 'epoll' during the io_uring file benchmark"),
            ("file io_uring 1024 1000000 0", "checksum mismatch"),
        ):
            with self.subTest(output=output), patch.object(run, "value", return_value=output):
                with self.assertRaisesRegex(ValueError, error):
                    run.measure_file_read("io_uring", "binary", "fixture", 1024, Path("/tmp"), {})


class ProvenanceTest(unittest.TestCase):
    def test_compiler_artifacts_include_present_compact_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary = root / "bin/keelc"
            runtime = root / "lib/libkeel_rt.a"
            compact = root / "lib/libkeel_rt_compact.a"
            binary.parent.mkdir(parents=True)
            runtime.parent.mkdir(parents=True)
            binary.write_bytes(b"compiler")
            binary.chmod(0o755)
            runtime.write_bytes(b"runtime")
            compact.write_bytes(b"compact")
            self.assertEqual(
                run.compiler_artifacts(binary),
                (binary.resolve(), runtime.resolve(), compact.resolve()),
            )

    def test_isolated_toolchain_places_compiler_runtime_and_stdlib_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            compiler = source / "build/keelc"
            runtime = source / "build/libkeel_rt.a"
            compact = source / "build/libkeel_rt_compact.a"
            compiler.parent.mkdir(parents=True)
            compiler.write_bytes(b"compiler")
            compiler.chmod(0o755)
            runtime.write_bytes(b"runtime")
            compact.write_bytes(b"compact")
            work = root / "work"
            toolchain, isolated, isolated_runtime, isolated_compact = run.isolate_toolchain(
                work, compiler, runtime, compact,
            )
            self.assertEqual(toolchain, work / "toolchain")
            self.assertEqual(isolated, toolchain / "bin/keelc")
            self.assertEqual(isolated_runtime, toolchain / "lib/libkeel_rt.a")
            self.assertEqual(isolated_compact, toolchain / "lib/libkeel_rt_compact.a")
            self.assertEqual(isolated.read_bytes(), b"compiler")
            self.assertEqual(isolated_runtime.read_bytes(), b"runtime")
            self.assertEqual(isolated_compact.read_bytes(), b"compact")

    def test_tree_hash_covers_relative_paths_and_contents(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            left, right = root / "left", root / "right"
            left.mkdir()
            right.mkdir()
            (left / "a.keel").write_text("one")
            (right / "a.keel").write_text("one")
            self.assertEqual(run.tree_sha256(left), run.tree_sha256(right))
            (right / "a.keel").write_text("two")
            self.assertNotEqual(run.tree_sha256(left), run.tree_sha256(right))
            (right / "b.keel").write_text("one")
            self.assertNotEqual(run.tree_sha256(left), run.tree_sha256(right))


class ProcessCleanupTest(unittest.TestCase):
    def tearDown(self):
        run.terminate_process_groups()
        run.TERMINATION_REQUESTED = False

    def test_sigterm_handler_requests_one_orderly_exit(self):
        with self.assertRaises(SystemExit) as raised:
            run.handle_sigterm(run.signal.SIGTERM, None)
        self.assertEqual(raised.exception.code, 128 + run.signal.SIGTERM)
        self.assertTrue(run.TERMINATION_REQUESTED)
        self.assertIsNone(run.handle_sigterm(run.signal.SIGTERM, None))

    def test_tracked_process_group_is_killed_and_removed(self):
        proc = run.spawn_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.assertIn(proc.pid, run.ACTIVE_PROCESS_GROUPS)
        run.terminate_process_groups()
        self.assertIsNotNone(proc.poll())
        self.assertNotIn(proc.pid, run.ACTIVE_PROCESS_GROUPS)


class ReportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        http_row = {
            "server_peak_rss_bytes": 4096, "rss_kib_per_connection": 0.03125,
            "qps": 60, "active_qps": 55, "heartbeats": 180, "missed_heartbeat_ticks": 0,
            "p50_us": 5050, "p99_us": 5100, "p999_us": 5150, "max_us": 5200,
            "errors": 0, "response_checksum": run.http_checksum(26),
        }
        spawn_row = {"wall_ms": 10, "peak_rss_bytes": 4096, "tasks": 1000, "checksum": 454645343}
        self.report = {
            "schema_version": "1.0",
            "suite": run.SUITE.name,
            "provenance": {"git_head_sha": "abc", "keelc_sha256": "123", "rounds": 1, "warmup": 1},
            "configuration": {
                "measured_connection_counts": [128], "skipped_connection_counts": [512],
                "nofile": {"max_supported_connections": 256},
            },
            "metrics": {
                "connections": {"keel-o3": {"128": run.summarize([http_row], run.HTTP_MEASURES)}},
                "spawn": {"keel-o3": run.summarize([spawn_row], run.SPAWN_MEASURES)},
            },
        }

    def cli_verify(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
            status = run.main(["--verify-sync", "--out-dir", str(self.directory)])
        return status, stderr.getvalue()

    def test_publish_and_verify_sync(self):
        run.publish_reports(self.report, self.directory)
        json_data = (self.directory / "results.json").read_bytes()
        md = (self.directory / "results.md").read_text()
        self.assertEqual(json.loads(json_data), self.report)
        self.assertIn(f"Report JSON SHA-256 `{hashlib.sha256(json_data).hexdigest()}`", md)
        self.assertIn(f"```json\n{json.dumps(self.report['provenance'], indent=2)}\n```", md)
        self.assertIn("Skipped widths 512", md)
        self.assertIn("454645343", md)
        self.assertIn("Scheduling Model", md)
        self.assertIn("fibers / 4-worker TaskMgr; caller reduction", md)
        self.assertEqual(self.cli_verify(), (0, ""))

    def test_verify_sync_detects_missing_and_tampered_reports(self):
        self.assertEqual(self.cli_verify()[0], 1)
        run.publish_reports(self.report, self.directory)
        json_path = self.directory / "results.json"
        with json_path.open("ab") as file:
            file.write(b"\n")
        status, error = self.cli_verify()
        self.assertEqual(status, 1)
        self.assertIn("SHA-256 does not match", error)
        run.publish_reports(self.report, self.directory)
        md_path = self.directory / "results.md"
        md_path.write_text(md_path.read_text().replace("454645343", "0"))
        status, error = self.cli_verify()
        self.assertEqual(status, 1)
        self.assertIn("differs from the rendered JSON", error)

    def test_file_backend_rows_and_skips_round_trip(self):
        self.report["configuration"]["file_io"] = {
            "block_bytes": 4096, "batch_depth": 16,
            "backends": {
                "epoll": {"status": "ok", "selected_backend": "epoll"},
                "io_uring": {
                    "status": "skipped", "selected_backend": "epoll", "reason": "ring setup unavailable",
                },
            },
        }
        row = {"reads": 1024, "checksum": 534773760, "wall_ms": 1, "reads_per_second": 1024000,
               "mib_per_second": 4000}
        self.report["metrics"]["file_io"] = {"epoll": run.summarize([row], run.FILE_MEASURES)}
        run.publish_reports(self.report, self.directory)
        self.assertEqual(json.loads((self.directory / "results.json").read_bytes()), self.report)
        markdown = self.directory / "results.md"
        contents = markdown.read_text()
        self.assertIn("## Keel positional file I/O", contents)
        self.assertIn("| epoll | epoll | Measured | 1,024 | 1.000 | 1,024,000.0 | 4,000.0 | 534773760 |", contents)
        self.assertIn("| io_uring | epoll | Skipped |", contents)
        self.assertIn("`io_uring` skipped. ring setup unavailable.", contents)
        self.assertEqual(self.cli_verify(), (0, ""))
        markdown.write_text(contents.replace("| 4,000.0 |", "| 5,000.0 |"))
        self.assertEqual(self.cli_verify()[0], 1)

    def test_failed_second_replace_restores_previous_report(self):
        run.publish_reports(self.report, self.directory)
        updated = deepcopy(self.report)
        updated["provenance"]["git_head_sha"] = "updated"
        replace = run.os.replace

        def fail_markdown(source, destination):
            if destination.name == "results.md":
                raise OSError("Markdown rename failed")
            replace(source, destination)

        with patch.object(run.os, "replace", side_effect=fail_markdown), self.assertRaises(OSError):
            run.publish_reports(updated, self.directory)
        self.assertEqual(self.cli_verify(), (0, ""))
        self.assertEqual(json.loads((self.directory / "results.json").read_bytes()), self.report)

    def test_interrupted_second_replace_restores_previous_pair(self):
        run.publish_reports(self.report, self.directory)
        previous_json = (self.directory / "results.json").read_bytes()
        previous_markdown = (self.directory / "results.md").read_bytes()
        updated = deepcopy(self.report)
        updated["provenance"]["git_head_sha"] = "updated"
        replace = run.os.replace

        def interrupt_markdown(source, destination):
            if destination.name == "results.md":
                raise KeyboardInterrupt
            replace(source, destination)

        with patch.object(run.os, "replace", side_effect=interrupt_markdown), self.assertRaises(KeyboardInterrupt):
            run.publish_reports(updated, self.directory)
        self.assertEqual((self.directory / "results.json").read_bytes(), previous_json)
        self.assertEqual((self.directory / "results.md").read_bytes(), previous_markdown)
        self.assertEqual(self.cli_verify(), (0, ""))
        run.publish_reports(updated, self.directory)
        self.assertEqual(self.cli_verify(), (0, ""))


if __name__ == "__main__":
    unittest.main()
