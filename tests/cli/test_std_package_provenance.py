"""Regression tests for reserved-package private visibility."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from bundled_sdk import stage_sdk


class StdPackageProvenanceTests(unittest.TestCase):
    def test_external_package_cannot_access_std_private_fields(self):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        cases = (
            ("std.bytes", "std.bytes.bytes", "Bytes", "count"),
            ("core.mem", "std.bytes.bytes", "Bytes", "count"),
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "consumer.kova"
            for package, module, type_name, field in cases:
                with self.subTest(package=package, type_name=type_name):
                    source.write_text(
                        f"package {package}\nimport {module}.{{{type_name}}}\n"
                        f"fn probe(value: {type_name}) -> i64 {{ return value.{field} }}\n"
                        "fn main() -> i64 { return 0 }\n", encoding="utf-8")
                    result = subprocess.run(
                        [compiler, "check", "--format=agent", source], cwd=directory,
                        capture_output=True, text=True, timeout=90,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    records = [json.loads(line) for line in result.stdout.splitlines()]
                    errors = [item for item in records if item.get("code") == "E0212"]
                    self.assertTrue(errors, records)
                    self.assertIn(field, errors[0]["msg"])
                    self.assertIn("public API", errors[0]["hint"])

    def test_spoofed_package_cannot_call_private_method(self):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "consumer.kova"
            source.write_text(
                "package std.bytes\nimport std.bytes.bytes.{Bytes}\n"
                "fn probe(mut value: Bytes) { let _ = value.grow(1) }\n", encoding="utf-8")
            result = subprocess.run(
                [compiler, "check", "--format=agent", source], cwd=directory,
                capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            errors = [item for item in records if item.get("code") == "E0211"]
            self.assertTrue(errors, records)
            self.assertIn("grow", errors[0]["msg"])
            self.assertIn("public API", errors[0]["hint"])

    def test_untrusted_siblings_keep_package_private_access(self):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sibling.kova").write_text(
                "package std.bytes\npub struct Sample { secret: i64 }\n", encoding="utf-8")
            source = root / "consumer.kova"
            source.write_text(
                "package std.bytes\nimport sibling.{Sample}\n"
                "fn probe(value: Sample) -> i64 { return value.secret }\n", encoding="utf-8")
            result = subprocess.run(
                [compiler, "check", source], cwd=directory,
                capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_distribution_derived_module_keeps_private_field_access(self):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            # Debug lowering needs the formatter and all its transitive dependencies.
            compiler, std, sdk = stage_sdk(compiler, workspace)
            example = std / "example" / "example.kova"
            example.parent.mkdir(parents=True)
            example.write_text(
                "package std.example\n\n"
                "@derive(Debug)\n"
                "pub struct Record {\n"
                "    secret: i64\n"
                "}\n\n"
                "pub fn sample() -> Record { return Record { secret: 7 } }\n",
                encoding="utf-8")
            environment = {
                **os.environ,
                **sdk,
                "KEEL_NO_CACHE": "1",
                "KEEL_GLOBAL_CACHE_DIR": str(workspace / "cache"),
            }

            consumer = workspace / "consumer.kova"
            consumer.write_text(
                "import std.example.{Record, sample}\n"
                "fn main() -> i64 {\n"
                "    let record = sample()\n"
                "    let _ = record.debug_str()\n"
                "    return 0\n"
                "}\n", encoding="utf-8")
            result = subprocess.run(
                [compiler, "check", "--format=agent", consumer], cwd=workspace,
                env=environment, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            spoof = workspace / "spoof.kova"
            spoof.write_text(
                "package std.example\n"
                "import std.example.{Record}\n"
                "fn probe(value: Record) -> i64 { return value.secret }\n",
                encoding="utf-8")
            result = subprocess.run(
                [compiler, "check", "--format=agent", spoof], cwd=workspace,
                env=environment, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            errors = [item for item in records if item.get("code") == "E0212"]
            self.assertTrue(errors, records)
            self.assertIn("secret", errors[0]["msg"])


if __name__ == "__main__":
    unittest.main()
