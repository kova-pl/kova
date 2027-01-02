import hashlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.b10_monorepo_incremental import generators, run


def sample_report():
    metrics = {}
    verification = {}
    for index, scenario in enumerate(run.SCENARIOS):
        profiles = {
            profile: {
                "wall_ms": run.summarize([10, 15, 20]),
                "peak_rss_bytes": run.summarize([1024**2] * 3),
            }
            for profile in run.PROFILES
        }
        profiles["keel"].update({phase: run.summarize([0, 1, 2]) for phase in run.KEEL_TIMINGS})
        metrics[scenario] = profiles
        checksum = 4644 if index == 0 else 4646
        verification[scenario] = {
            "expected_checksum": checksum,
            "checksums": {profile: [checksum] * 3 for profile in run.RUNTIME_PROFILES},
        }
    return {
        "schema_version": "1.0",
        "suite": run.SUITE.name,
        "provenance": {
            "git_head_sha": "1" * 40,
            "git_dirty": False,
            "kova_sha256": "2" * 64,
            "libkeel_rt_sha256": "3" * 64,
            "platform": "test",
            "cpu": "test",
            "logical_cpus": 8,
            "memory_bytes": 16 * 1024**3,
            "rounds": 3,
            "warmup": 1,
            "smoke": False,
            "timestamp_utc": "2026-01-01T00:00:00+00:00",
            "toolchains": {"go": {"version": "go test"}},
        },
        "workload": {
            "packages": 20,
            "package_dag_edges": 24,
            "package_source_lines": {"keel": 6510, "go": 6571, "rust": 6427},
            "edited_leaf": "pkg19",
        },
        "metrics": metrics,
        "verification": verification,
    }


class CLITest(unittest.TestCase):
    def test_defaults_and_explicit_flags(self):
        defaults = run.parse_args([])
        self.assertEqual((defaults.packages, defaults.rounds, defaults.warmup), (500, 3, 1))
        self.assertEqual(defaults.out_dir, run.SUITE)
        self.assertIsNone(defaults.kova)
        self.assertFalse(defaults.verify_sync)

        args = run.parse_args([
            "--kova", "/tmp/kova", "--packages", "40", "--rounds", "2",
            "--out-dir", "/tmp/b10", "--verify-sync",
        ])
        self.assertEqual((args.packages, args.rounds, args.warmup), (40, 2, 1))
        self.assertEqual(args.kova, Path("/tmp/kova"))
        self.assertEqual(args.out_dir, Path("/tmp/b10"))
        self.assertTrue(args.verify_sync)

    def test_smoke_uses_twenty_packages_and_one_round(self):
        args = run.parse_args(["--packages", "30", "--rounds", "5", "--smoke"])
        self.assertEqual((args.packages, args.rounds, args.warmup), (20, 1, 0))

    def test_invalid_counts(self):
        with redirect_stderr(io.StringIO()):
            for flag, value in (("--packages", "1"), ("--rounds", "0")):
                with self.subTest(flag=flag), self.assertRaises(SystemExit):
                    run.parse_args([flag, value])


class EnvironmentTest(unittest.TestCase):
    def test_go_cache_program_is_not_inherited(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"GOCACHEPROG": "/tmp/cache-helper"},
        ):
            env = run.build_environment(Path(temporary) / "tmp")
        self.assertNotIn("GOCACHEPROG", env)


class ReportTest(unittest.TestCase):
    def test_provenance_and_phases(self):
        report = sample_report()
        digest = "a" * 64
        markdown = run.render_markdown(report, digest)
        provenance_block = markdown.split("```json\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(json.loads(provenance_block), report["provenance"])
        self.assertIn(f"Report JSON SHA-256 `{digest}`", markdown)
        for phase in (*run.KEEL_TIMINGS, "cgu_hits/total"):
            self.assertIn(f"| {phase} |", markdown)
        self.assertIn("| leaf_body_edit | 4646 | 4646 | 4646 | 4646 |", markdown)
        self.assertIn("Go's default action IDs include the absolute package directory", markdown)
        self.assertIn("standard-library artifacts", markdown)

    def test_verify_sync_cli(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            args = ["--verify-sync", "--out-dir", temporary, "--kova", "/missing/kova"]
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                self.assertEqual(run.main(args), 1)
                run.publish(sample_report(), directory)
                json_path = directory / "results.json"
                md_path = directory / "results.md"
                digest = hashlib.sha256(json_path.read_bytes()).hexdigest()
                markdown = md_path.read_text()
                self.assertIn(digest, markdown)
                self.assertEqual(run.main(args), 0)
                md_path.write_text(markdown + "\ntampered\n")
                self.assertEqual(run.main(args), 1)
                md_path.write_text(markdown)
                with json_path.open("ab") as output:
                    output.write(b"\n")
                self.assertEqual(run.main(args), 1)
            self.assertEqual(sorted(path.name for path in directory.iterdir()), ["results.json", "results.md"])

    def test_publish_rolls_back_on_markdown_rename_failure(self):
        replace = os.replace

        def fail_markdown(source, destination):
            if Path(source).name == "results.md" and Path(destination).name == "results.md":
                raise OSError("test failure publishing Markdown")
            replace(source, destination)

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            run.publish(sample_report(), directory)
            prior_json = (directory / "results.json").read_bytes()
            prior_md = (directory / "results.md").read_bytes()
            revised = sample_report()
            revised["provenance"]["git_dirty"] = True
            with patch.object(run.os, "replace", side_effect=fail_markdown):
                with self.assertRaisesRegex(OSError, "test failure"):
                    run.publish(revised, directory)
            self.assertEqual((directory / "results.json").read_bytes(), prior_json)
            self.assertEqual((directory / "results.md").read_bytes(), prior_md)
            run.verify_sync(directory)

    def test_publish_rolls_back_on_keyboard_interrupt(self):
        replace = os.replace

        def interrupt_markdown(source, destination):
            if Path(source).name == "results.md" and Path(destination).name == "results.md":
                raise KeyboardInterrupt
            replace(source, destination)

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            run.publish(sample_report(), directory)
            prior_json = (directory / "results.json").read_bytes()
            prior_md = (directory / "results.md").read_bytes()
            revised = sample_report()
            revised["provenance"]["git_dirty"] = True
            with patch.object(run.os, "replace", side_effect=interrupt_markdown):
                with self.assertRaises(KeyboardInterrupt):
                    run.publish(revised, directory)
            self.assertEqual((directory / "results.json").read_bytes(), prior_json)
            self.assertEqual((directory / "results.md").read_bytes(), prior_md)
            run.verify_sync(directory)


class GeneratorTest(unittest.TestCase):
    def test_dag_and_reference_checksums(self):
        graph = generators.package_graph(20)
        self.assertEqual(graph[0], [])
        self.assertEqual(graph[5], [2, 3])
        self.assertEqual(graph[15], [7, 13])
        self.assertEqual(generators.leaf_packages(graph), [10, 12, 14, 15, 16, 17, 18, 19])
        self.assertEqual(generators.expected_checksum(graph), 85058)
        self.assertEqual(generators.expected_checksum(graph, edited_leaf=19), 85060)
        root_sum = generators.expected_checksum(graph, edited_leaf=19, edited_root=True)
        self.assertEqual(root_sum, 336976)
        self.assertGreater(root_sum, 85060)
        full = generators.package_graph(500)
        self.assertEqual(full[35], [17, 32, 33])
        self.assertEqual(generators.expected_checksum(full), 73353806)
        self.assertEqual(generators.expected_checksum(full, edited_leaf=499), 73353808)
        self.assertEqual(
            generators.expected_checksum(full, edited_leaf=499, edited_root=True),
            183849820,
        )
        with self.assertRaisesRegex(ValueError, "expected checksum 85060"):
            generators.verify_checksum("85058\n", 85060, "test")

    def test_process_tree_rss_sums_descendants(self):
        table = [(10, 1, 1024), (20, 10, 4096), (21, 10, 8192), (30, 20, 2048), (99, 1, 65536)]
        with patch.object(run, "_process_table", return_value=(table, False)):
            self.assertEqual(run.sample_process_tree_rss(10, exclude_root=True), (4096 + 8192 + 2048, 3, False))
            self.assertEqual(run.sample_process_tree_rss(10, exclude_root=False), (1024 + 4096 + 8192 + 2048, 3, False))
            # Never substitute the /usr/bin/time wrapper PID when no descendants were sampled.
            self.assertEqual(run.sample_process_tree_rss(99, exclude_root=True), (0, 0, False))

    def test_summarize_handles_none_entries(self):
        self.assertEqual(run.summarize([None]), {"median": None, "min": None, "max": None, "rounds": [None]})
        self.assertEqual(run.summarize([None, 10, 20]), {"median": 15.0, "min": 10, "max": 20, "rounds": [None, 10, 20]})

    def test_edit_scope_in_all_workspaces(self):
        graph = generators.package_graph(20)
        with tempfile.TemporaryDirectory() as temporary:
            for language in ("keel", "go", "rust"):
                with self.subTest(language=language):
                    workspace = generators.write_workspace(language, Path(temporary) / language, graph)
                    self.assertEqual(len(workspace.package_files), 20)
                    self.assertGreater(workspace.package_lines, 20 * 310)
                    self.assertLess(workspace.package_lines, 20 * 340)
                    before = [path.read_text() for path in workspace.package_files]
                    generators.edit_leaf_body(workspace, 19)
                    after = [path.read_text() for path in workspace.package_files]
                    self.assertEqual(before[:-1], after[:-1])
                    self.assertEqual(before[-1].replace("return 3", "return 5", 1), after[-1])
                    generators.edit_root_interface(workspace)
                    root_edit = [path.read_text() for path in workspace.package_files]
                    self.assertEqual(after[1:], root_edit[1:])
                    self.assertEqual(root_edit[0].count("\n"), after[0].count("\n") + 1)
                    self.assertIn("extra" if language != "go" else "Extra", root_edit[0])
                    self.assertIn("a * 3 + b * 5 + 11", root_edit[0])
                    if language == "rust":
                        self.assertIn("#[repr(C)]", root_edit[0])


if __name__ == "__main__":
    unittest.main()
