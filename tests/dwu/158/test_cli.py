"""CLI contract tests for validation, manifests, generation, and lifetimes."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import support


class CliTests(support.ToolTestCase):
    def test_validate_reports_pinned_surface(self) -> None:
        result = support.run_cli(["validate", "--wit", str(support.WIT_ROOT)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("validated 24 interfaces and 4 worlds", result.stdout)

    def test_manifest_stdout_is_byte_identical_to_checked_in_pin(self) -> None:
        result = support.run_cli(["manifest", "--wit", str(support.WIT_ROOT)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.encode("utf-8"),
            (support.WIT_ROOT / "manifest.json").read_bytes(),
        )

    def test_manifest_check_succeeds_and_detects_drift(self) -> None:
        path = support.WIT_ROOT / "manifest.json"
        result = support.run_cli(
            [
                "manifest",
                "--wit",
                str(support.WIT_ROOT),
                "--output",
                str(path),
                "--check",
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with tempfile.TemporaryDirectory(prefix="dwu-158-manifest-") as temporary:
            changed = Path(temporary) / "manifest.json"
            changed.write_bytes(path.read_bytes() + b" \n")
            result = support.run_cli(
                [
                    "manifest",
                    "--wit",
                    str(support.WIT_ROOT),
                    "--output",
                    str(changed),
                    "--check",
                ]
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("manifest differs", result.stderr)

    def test_generate_check_matches_checked_in_golden(self) -> None:
        result = support.run_cli(
            [
                "generate",
                "--wit",
                str(support.WIT_ROOT),
                "--out",
                str(support.GOLDEN_ROOT),
                "--check",
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("generation verified", result.stdout)

    def test_generate_world_subset_only_emits_selected_world(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-subset-") as temporary:
            directory = Path(temporary)
            result = support.run_cli(
                [
                    "generate",
                    "--wit",
                    str(support.WIT_ROOT),
                    "--out",
                    str(directory),
                    "--world",
                    "wasi:http@0.2.0/proxy",
                ]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            generation = json.loads(
                (directory / "generation.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                [item["id"] for item in generation["worlds"]],
                ["wasi:http@0.2.0/proxy"],
            )
            self.assertTrue((directory / "wasi-http-proxy-0.2.0").is_dir())
            self.assertFalse((directory / "wasi-cli-command-0.2.0").exists())

    def test_generate_accepts_component_style_world_selector(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-component-") as temporary:
            directory = Path(temporary)
            result = support.run_cli(
                [
                    "generate",
                    "--wit",
                    str(support.WIT_ROOT),
                    "--out",
                    str(directory),
                    "--world",
                    "wasi:cli/command@0.2.0",
                ]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            generation = json.loads(
                (directory / "generation.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                generation["worlds"][0]["component_id"],
                "wasi:cli/command@0.2.0",
            )

    def test_generate_removes_only_previous_artifacts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-cleanup-") as temporary:
            directory = Path(temporary)
            generate = ["generate", "--wit", str(support.WIT_ROOT), "--out", temporary]
            command = directory / "wasi-cli-command-0.2.0"
            proxy = directory / "wasi-http-proxy-0.2.0"
            unrelated = {
                directory / "notes.txt": b"user notes",
                directory / "custom" / "bindings.h": b"user header",
                command / "notes.txt": b"command notes",
                proxy / "bindings.h.tmp": b"proxy notes",
            }
            for path, data in unrelated.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            result = support.run_cli([*generate, "--world", "command"])
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in support.ARTIFACT_NAMES:
                self.assertTrue((command / name).is_file(), name)

            result = support.run_cli([*generate, "--world", "proxy"])
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in support.ARTIFACT_NAMES:
                self.assertFalse((command / name).exists(), name)
                self.assertTrue((proxy / name).is_file(), name)
            for path, data in unrelated.items():
                self.assertEqual(path.read_bytes(), data, path)

    def test_generate_cleanup_does_not_follow_stale_world_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-cleanup-link-") as temporary:
            directory = Path(temporary)
            output = directory / "output"
            outside = directory / "outside"
            generate = ["generate", "--wit", str(support.WIT_ROOT), "--out", str(output)]
            result = support.run_cli([*generate, "--world", "command"])
            self.assertEqual(result.returncode, 0, result.stderr)
            command = output / "wasi-cli-command-0.2.0"
            command.rename(outside)
            command.symlink_to(outside, target_is_directory=True)

            result = support.run_cli([*generate, "--world", "proxy"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(command.is_symlink())
            for name in support.ARTIFACT_NAMES:
                self.assertTrue((outside / name).is_file(), name)

    def test_unknown_world_is_a_usage_error(self) -> None:
        result = support.run_cli(
            [
                "generate",
                "--wit",
                str(support.WIT_ROOT),
                "--out",
                "/tmp/dwu-158-never-created",
                "--world",
                "missing",
            ]
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("matched 0 worlds", result.stderr)

    def test_malformed_wit_exits_with_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-bad-") as temporary:
            directory = Path(temporary)
            (directory / "bad.wit").write_text(
                "package fixture:bad@1.0.0;\ninterface x { f: func(; }\n",
                encoding="utf-8",
            )
            result = support.run_cli(["validate", "--wit", str(directory)])
            self.assertEqual(result.returncode, 2)
            self.assertIn("bad.wit:", result.stderr)

    def test_lifetime_errors_are_json_even_without_handles(self) -> None:
        result = support.run_cli(
            [
                "lifetime",
                "--trace",
                str(support.FIXTURES / "double_drop.trace"),
            ]
        )
        self.assertEqual(result.returncode, 1)
        value = json.loads(result.stdout)
        self.assertEqual(value["error"], "double-drop")
        self.assertTrue(value["message"])


if __name__ == "__main__":
    unittest.main()
