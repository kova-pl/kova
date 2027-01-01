"""Regression tests for KOV-1793: reject unknown enum variants in expressions and patterns."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "stage1-bin" / f"kova{EXE}")).resolve()


def _run_kova(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
    return subprocess.run(
        [str(COMPILER), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60, encoding="utf-8",
    )


class UnknownEnumVariantTests(unittest.TestCase):
    def test_local_enum_unknown_variants_and_arity_rejected(self) -> None:
        source = """enum Color {
    Red
    Green
    Blue(i64)
    Pair(i64, i64)
}

fn bad_exprs() -> Color {
    let a = Color.NonExistentVariant
    let b = Color.Nope(42)
    let c: Color = .MissingInferred
    let d: Color = .MissingInferredCall(1)
    let e = Color.Blue
    let f = Color.Red(1)
    let g = Color.Pair(1)
    let _ = (b, c, d, e, f, g)
    return a
}

fn bad_pats(c: Color) -> i64 {
    return match c {
        Color.Red => 1,
        Color.AlsoFake => 2,
        Color.FakePayload(x) => x,
        Color.Blue => 3,
        Color.Red(x) => x,
        Color.Pair(x) => x,
        _ => 0,
    }
}

fn main() {
    let _ = bad_exprs()
    let _ = bad_pats(Color.Red)
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local_bad.kova"
            path.write_text(source, encoding="utf-8")
            res = _run_kova(["check", str(path)], Path(tmp))
            out = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, out)
            for expected in [
                "error[E0201]: unknown enum variant `NonExistentVariant` on enum `Color`",
                "error[E0201]: unknown enum variant `Nope` on enum `Color`",
                "error[E0201]: unknown enum variant `MissingInferred` on enum `Color`",
                "error[E0201]: unknown enum variant `MissingInferredCall` on enum `Color`",
                "error[E0201]: unknown enum variant `AlsoFake` on enum `Color`",
                "error[E0201]: unknown enum variant `FakePayload` on enum `Color`",
                "error[E0202]: enum variant `Blue` expects 1 argument(s), found 0",
                "error[E0202]: enum variant `Red` expects 0 argument(s), found 1",
                "error[E0202]: enum variant `Pair` expects 2 argument(s), found 1",
                "error[E0202]: enum variant `Blue` expects 1 payload field(s), found 0",
                "error[E0202]: enum variant `Red` expects 0 payload field(s), found 1",
                "error[E0202]: enum variant `Pair` expects 2 payload field(s), found 1",
            ]:
                self.assertIn(expected, out)

    def test_imported_enum_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)
            (pkg / "kova.toml").write_text(
                '[package]\nname = "kov1793_imported"\nversion = "0.1.0"\nedition = "2026"\n',
                encoding="utf-8",
            )
            src = pkg / "src"
            src.mkdir()
            (src / "types.kova").write_text(
                """package types
pub enum RemoteStatus {
    Ok
    Pending(i64)
    Pair(i64, i64)
}
""",
                encoding="utf-8",
            )

            valid = src / "valid.kova"
            valid.write_text(
                """import types.{RemoteStatus}

enum LocalKind {
    Empty
    Single(i64)
    Both(i64, i64)
}

fn eval_remote(s: RemoteStatus) -> i64 {
    return match s {
        RemoteStatus.Ok => 10,
        RemoteStatus.Pending(v) => v,
        RemoteStatus.Pair(x, y) => x + y,
    }
}

fn eval_local(k: LocalKind) -> i64 {
    return match k {
        LocalKind.Empty => 1,
        LocalKind.Single(v) => v,
        LocalKind.Both(a, b) => a * b,
    }
}

fn main() {
    let r1: RemoteStatus = .Ok
    let r2: RemoteStatus = .Pending(32)
    let r3 = RemoteStatus.Pair(20, 22)
    assert_eq(eval_remote(r1), 10)
    assert_eq(eval_remote(r2), 32)
    assert_eq(eval_remote(r3), 42)
    let l1: LocalKind = .Empty
    let l2 = LocalKind.Single(7)
    let l3 = LocalKind.Both(6, 7)
    assert_eq(eval_local(l1), 1)
    assert_eq(eval_local(l2), 7)
    assert_eq(eval_local(l3), 42)
}
""",
                encoding="utf-8",
            )
            res_ok = _run_kova(["check", str(valid)], pkg)
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

            invalid = src / "invalid.kova"
            invalid.write_text(
                """import types.{RemoteStatus}

fn bad_imported(s: RemoteStatus) -> i64 {
    let a = RemoteStatus.NonExistent
    let b = RemoteStatus.Nope(42)
    let c: RemoteStatus = .Ghost
    let d: RemoteStatus = .GhostCall(1)
    let _ = (a, b, c, d)
    return match s {
        RemoteStatus.UnknownUnit => 1,
        RemoteStatus.UnknownPayload(x) => x,
        _ => 0,
    }
}

fn main() {
    let _ = bad_imported(RemoteStatus.Ok)
}
""",
                encoding="utf-8",
            )
            res_bad = _run_kova(["check", str(invalid)], pkg)
            out_bad = res_bad.stdout + res_bad.stderr
            self.assertNotEqual(res_bad.returncode, 0, out_bad)
            for expected in [
                "error[E0201]: unknown enum variant `NonExistent` on enum `RemoteStatus`",
                "error[E0201]: unknown enum variant `Nope` on enum `RemoteStatus`",
                "error[E0201]: unknown enum variant `Ghost` on enum `RemoteStatus`",
                "error[E0201]: unknown enum variant `GhostCall` on enum `RemoteStatus`",
                "error[E0201]: unknown enum variant `UnknownUnit` on enum `RemoteStatus`",
                "error[E0201]: unknown enum variant `UnknownPayload` on enum `RemoteStatus`",
            ]:
                self.assertIn(expected, out_bad)


if __name__ == "__main__":
    unittest.main()
