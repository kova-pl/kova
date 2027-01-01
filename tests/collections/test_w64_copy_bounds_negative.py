#!/usr/bin/env python3
"""Verify non-Copy / @unique element shallow-copy methods are rejected at compile time with E0208."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def find_kova() -> str:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for candidate in ("kova", "kova.exe"):
        found = shutil.which(candidate)
        if found:
            return found
    raise RuntimeError("kova binary not found (set KOVA_BIN or add kova to PATH)")


NEGATIVE_CASES = {
    "vec_clone": """package main
import std.collections.{Vec}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut outer = Vec[Vec[i64]].new()
    outer.push(move inner)
    let outer2 = outer.clone()
    let _ = outer2.len()
}
""",
    "vec_index_get": """package main
import std.collections.{Vec}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut outer = Vec[Vec[i64]].new()
    outer.push(move inner)
    let copy = outer.index_get(0)
    let _ = copy.len()
}
""",
    "vec_iter_get": """package main
import std.collections.{Vec}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut outer = Vec[Vec[i64]].new()
    outer.push(move inner)
    let copy = outer.iter_get(0)
    let _ = copy.len()
}
""",
    "bounded_vec_get": """package main
import std.collections.{Vec, BoundedVec}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut bv = BoundedVec[Vec[i64]].new(2)
    let _ = bv.push(move inner)
    let _ = bv.get(0)
}
""",
    "bounded_vec_iter_get": """package main
import std.collections.{Vec, BoundedVec}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut bv = BoundedVec[Vec[i64]].new(2)
    let _ = bv.push(move inner)
    let copy = bv.iter_get(0)
    let _ = copy.len()
}
""",
    "deque_iter_get": """package main
import std.collections.{Vec, Deque}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut dq = Deque[Vec[i64]].new()
    dq.push_back(move inner)
    let copy = dq.iter_get(0)
    let _ = copy.len()
}
""",
    "ring_buf_iter_get": """package main
import std.collections.{Vec}
import std.collections.ring_buf.{RingBuf}
fn main() -> void {
    let mut inner = Vec[i64].new()
    inner.push(42)
    let mut rb = RingBuf[Vec[i64]].with_capacity(2)
    let _ = rb.push(move inner)
    let copy = rb.iter_get(0)
    let _ = copy.len()
}
""",
}


def main() -> int:
    kova = find_kova()
    env = os.environ.copy()
    env.pop("Z3_BIN", None)
    env["KOVA_NO_CACHE"] = "1"

    with tempfile.TemporaryDirectory(prefix="w64_neg_") as td:
        for name, src in NEGATIVE_CASES.items():
            path = Path(td) / f"{name}.kova"
            path.write_text(src, encoding="utf-8")
            proc = subprocess.run(
                [kova, "check", str(path)],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            combined = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode == 0 or "[E0208]" not in combined:
                print(
                    f"FAIL {name}: expected non-zero exit with [E0208], got rc={proc.returncode}\n{combined}",
                    file=sys.stderr,
                )
                return 1
            print(f"OK {name}: rejected with [E0208]")

    pos = ROOT / "tests" / "collections" / "w64_copy_bounds_test.kova"
    proc = subprocess.run(
        [kova, "check", str(pos)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or (proc.stderr or "").strip():
        print(
            f"FAIL positive test: rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}",
            file=sys.stderr,
        )
        return 1
    print("OK positive test: 0 diagnostics")
    return 0


if __name__ == "__main__":
    sys.exit(main())
