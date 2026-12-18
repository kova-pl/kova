"""KOV-1483 postfix error propagation and migration diagnostics."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KOVA = ROOT / "build" / "kova"


def check(source: Path) -> list[dict]:
    result = subprocess.run(
        [str(KOVA), "check", str(source), "--format=json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode in (0, 1), (result.returncode, result.stdout, result.stderr)
    return json.loads(result.stdout)["targets"][0]["diagnostics"]


def write(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


class TestKov1483QmarkOnly(unittest.TestCase):
    def test_qmark_propagates_through_from(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = write(
                Path(tmp),
                "qmark_from.kova",
                """
enum DbError { Busy }
enum AppError { Db(DbError) }

impl From[DbError] for AppError {
    pub fn from(value: DbError) -> AppError {
        return AppError.Db(value)
    }
}

fn load(fail: bool) -> Result[i64, DbError] {
    if fail { return Err(DbError.Busy) }
    return Ok(7)
}

fn use_postfix(fail: bool) -> Result[i64, AppError] {
    let value = load(fail)?
    return Ok(value)
}

fn main() -> i64 {
    assert_eq(use_postfix(false) catch { 0 }, 7)
    let failed = match use_postfix(true) {
        Ok(_) => false,
        Err(AppError.Db(DbError.Busy)) => true,
    }
    assert(failed)
    return 0
}
""",
            )
            self.assertEqual(check(source), [])
            run = subprocess.run(
                [str(KOVA), "run", str(source)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))

    def test_prefix_try_reports_e0920(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = write(
                Path(tmp),
                "prefix_try.kova",
                """
fn load() -> Result[i64, i64] {
    return Ok(7)
}

fn old_prefix() -> Result[i64, i64] {
    let value = try load()
    return Ok(value)
}

fn main() -> i64 {
    return old_prefix() catch { 0 }
}
""",
            )
            diagnostics = check(source)
            e0920 = [
                item
                for item in diagnostics
                if item["code"] == "E0920"
                and "prefix 'try expr' has been removed" in item["message"]
                and "postfix 'expr?'" in item["message"]
            ]
            self.assertEqual(len(e0920), 1, diagnostics)

    def test_comptime_prefix_try_reports_e0920(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = write(
                Path(tmp),
                "comptime_prefix_try.kova",
                """
comptime fn helper() -> Result[i64, i64] {
    let x = try Ok(1)
    return Ok(x)
}

const VALUE: i64 = helper() catch { 0 }

fn main() -> i64 {
    return VALUE
}
""",
            )
            diagnostics = check(source)
            self.assertTrue(
                any(
                    item["code"] == "E0920"
                    and "prefix 'try expr' has been removed" in item["message"]
                    and "postfix 'expr?'" in item["message"]
                    for item in diagnostics
                ),
                diagnostics,
            )

    def test_immutable_binding_reports_e0203_with_mut_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = write(
                Path(tmp),
                "immutable_mutation.kova",
                """
fn main() -> i64 {
    let value = 1
    value = 2
    return value
}
""",
            )
            diagnostics = check(source)
            self.assertTrue(
                any(
                    item["code"] == "E0203" and "help: add 'mut' to binding" in item["message"]
                    for item in diagnostics
                ),
                diagnostics,
            )

    def test_mut_self_method_reports_e0203_with_mut_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = write(
                Path(tmp),
                "immutable_mut_self.kova",
                """
struct Counter { n: i64 }

impl Counter {
    fn inc(mut self) {
        self.n += 1
    }
}

fn main() -> i64 {
    let c = Counter { n: 0 }
    c.inc()
    return c.n
}
""",
            )
            diagnostics = check(source)
            self.assertTrue(
                any(
                    item["code"] == "E0203" and "help: add 'mut' to binding" in item["message"]
                    for item in diagnostics
                ),
                diagnostics,
            )


if __name__ == "__main__":
    unittest.main()
