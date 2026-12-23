"""PR-I2 regression coverage for declaration/body identity and recheck telemetry."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


BASE = """package main

{decls}
fn untouched() -> i64 {{ return 7 }}
fn main() -> i64 {{ return changed(0) }}
"""


CASES = {
    "body": (
        "fn changed(delta: i64) -> i64 {{ return 41 }}",
        "fn changed(delta: i64) -> i64 {{ return 42 }}",
    ),
    "signature": (
        "fn changed(delta: i64) -> i64 {{ return 41 + delta }}",
        "fn changed(delta: u64) -> i64 {{ return 41 }}",
    ),
    "layout": (
        "struct Pair { value: i64 }\nfn changed(delta: i64) -> i64 {{ let p = Pair {{ value: 41 }}; return p.value }}",
        "struct Pair { value: i64, tag: i64 }\nfn changed(delta: i64) -> i64 {{ let p = Pair {{ value: 41, tag: 1 }}; return p.value }}",
    ),
    "abi": (
        "struct Pair { value: i64 }\nfn changed(delta: i64) -> i64 {{ let p = Pair {{ value: 41 }}; return p.value }}",
        "@repr(.c)\nstruct Pair { value: i64 }\nfn changed(delta: i64) -> i64 {{ let p = Pair {{ value: 41 }}; return p.value }}",
    ),
}


@unittest.skipUnless(KOVA.is_file(), "set KOVA_BIN or build build/kova to run CLI coverage")
class Rfc05BodyEarlyCutoffTest(unittest.TestCase):
    def run_build(self, root: Path) -> tuple[subprocess.CompletedProcess[str], dict]:
        output = root / "program"
        result = subprocess.run(
            [str(KOVA), "build", str(root / "main.kova"), "--opt=0", "-o", str(output),
             "--timings", "--format=json"],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=300,
            env=dict(os.environ, KEEL_FRONTEND_CACHE="1", KEEL_CGU_CACHE="1",
                     KEEL_NOOP_FASTPATH="0", KOVA_CACHE_DIR=str(root / "cache")),
        )
        if result.returncode != 0:
            self.fail(result.stdout + result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        return result, report

    def build_variant(self, source: str, root: Path) -> tuple[int, str, dict]:
        root.mkdir(parents=True, exist_ok=True)
        (root / "main.kova").write_text(source, encoding="utf-8")
        _, report = self.run_build(root)
        program = subprocess.run([str(root / "program")], cwd=root, capture_output=True, text=True, timeout=30)
        return program.returncode, program.stdout, report

    def test_body_edit_matches_clean_build_and_reports_one_recheck(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-body-") as directory:
            root = Path(directory)
            before, after = CASES["body"]
            (root / "main.kova").write_text(BASE.format(decls=before), encoding="utf-8")
            self.run_build(root)
            (root / "main.kova").write_text(BASE.format(decls=after), encoding="utf-8")
            incremental_rc, incremental_out, incremental_report = self.build_variant(
                BASE.format(decls=after), root
            )

            clean = root / "clean"
            clean_rc, clean_out, clean_report = self.build_variant(BASE.format(decls=after), clean)
            self.assertEqual((incremental_rc, incremental_out), (clean_rc, clean_out))
            self.assertEqual(incremental_report.get("rechecked_fns"), 1)
            self.assertGreaterEqual(
                incremental_report.get("cgu_hits", 0),
                incremental_report.get("cgu_total", 0) - 1,
            )

    def test_signature_layout_and_abi_edits_match_clean_builds(self):
        for name, (before, after) in CASES.items():
            if name == "body":
                continue
            with self.subTest(change=name), tempfile.TemporaryDirectory(prefix=f"kova-rfc05-{name}-") as directory:
                root = Path(directory)
                self.build_variant(BASE.format(decls=before), root)
                incremental = self.build_variant(BASE.format(decls=after), root)
                clean = self.build_variant(BASE.format(decls=after), root / "clean")
                self.assertEqual(incremental[:2], clean[:2])


if __name__ == "__main__":
    unittest.main()
