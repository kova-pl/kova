"""Regression tests for reserved-package private visibility."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class StdPackageProvenanceTests(unittest.TestCase):
    def test_external_package_cannot_access_std_private_fields(self):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        cases = (
            ("std.bytes", "std.bytes.shared_bridge", "PageLease", "mapping_cookie"),
            ("std.bytes", "std.bytes.verified_frame", "ExternalBufferCapsule", "release_cookie"),
            ("core.mem", "std.bytes.shared_bridge", "PageLease", "mapping_cookie"),
            ("core.mem", "std.bytes.verified_frame", "ExternalBufferCapsule", "release_cookie"),
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "consumer.kova"
            for package, module, type_name, field in cases:
                with self.subTest(package=package, type_name=type_name):
                    source.write_text(
                        f"package {package}\nimport {module}.{{{type_name}}}\n"
                        f"fn probe(value: {type_name}) -> u64 {{ return value.{field} }}\n"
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
                "fn probe() { let _ = Bytes.from_runtime(0) }\n", encoding="utf-8")
            result = subprocess.run(
                [compiler, "check", "--format=agent", source], cwd=directory,
                capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            errors = [item for item in records if item.get("code") == "E0211"]
            self.assertTrue(errors, records)
            self.assertIn("from_runtime", errors[0]["msg"])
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


if __name__ == "__main__":
    unittest.main()
