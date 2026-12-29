"""KOV-1798: suppress W0801 warnings for compiler-owned std annotations."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KOVA = Path(os.environ.get("KOVA_BIN", str(ROOT / "build" / "kova")))


def check_json(source: Path, cache_dir: Path) -> list[dict]:
    result = subprocess.run(
        [
            str(KOVA),
            "check",
            "--format=json",
            "--global-cache-dir",
            str(cache_dir),
            str(source),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120, encoding="utf-8",
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    return json.loads(result.stdout)["targets"][0]["diagnostics"]


def write(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


class TestKov1798StdW0801(unittest.TestCase):
    def test_std_bytes_and_mem_emit_zero_w0801(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = write(
                tmp_path,
                "std_bytes_mem.kova",
                """import std.bytes.{Bytes}
import std.mem

fn main() -> i32 {
    let b = Bytes.new()
    return builtin.lossy_to[i32](b.len())
}
""",
            )
            diags = check_json(source, tmp_path / "cache")
            w0801 = [d for d in diags if d.get("code") == "W0801"]
            self.assertEqual(w0801, [], f"unexpected W0801 diagnostics: {w0801}")

    def test_std_collections_sync_rwlock_io_emit_zero_w0801(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = write(
                tmp_path,
                "std_multi.kova",
                """import std.collections.{Vec}
import std.sync.{Mutex}
import std.sync.rwlock.{RwLock}
import std.io

fn main() -> i32 {
    let mut v: Vec[i32] = Vec[i32].new()
    v.push(1)
    return builtin.lossy_to[i32](v.len())
}
""",
            )
            diags = check_json(source, tmp_path / "cache")
            w0801 = [d for d in diags if d.get("code") == "W0801"]
            self.assertEqual(w0801, [], f"unexpected W0801 diagnostics: {w0801}")

    def test_user_unknown_annotation_still_emits_w0801(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = write(
                tmp_path,
                "user_unknown_ann.kova",
                """import std.bytes.{Bytes}
import std.mem

@foo
fn bar() -> i32 {
    return 1
}

fn main() -> i32 {
    let b = Bytes.new()
    return bar() + builtin.lossy_to[i32](b.len())
}
""",
            )
            diags = check_json(source, tmp_path / "cache")
            w0801 = [d for d in diags if d.get("code") == "W0801"]
            self.assertTrue(
                any("@foo" in d.get("message", "") for d in w0801),
                f"expected W0801 for @foo, got: {diags}",
            )
            std_w0801 = [
                d
                for d in w0801
                if str(d.get("package", "")).startswith("std.")
                or d.get("package") == "std"
            ]
            self.assertEqual(std_w0801, [], f"unexpected std W0801: {std_w0801}")

    def test_compiler_owned_annotations_in_user_code_still_warn_w0801(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = write(
                tmp_path,
                "user_compiler_ann.kova",
                """@lang("bytes")
struct FakeBytes { x: i64 }

@trusted_sync
struct FakeSync { x: i64 }

fn main() -> i32 {
    return 0
}
""",
            )
            diags = check_json(source, tmp_path / "cache")
            w0801 = [d for d in diags if d.get("code") == "W0801"]
            self.assertTrue(
                any("@lang" in d.get("message", "") for d in w0801),
                f"expected W0801 for user @lang, got: {diags}",
            )
            self.assertTrue(
                any("@trusted_sync" in d.get("message", "") for d in w0801),
                f"expected W0801 for user @trusted_sync, got: {diags}",
            )


if __name__ == "__main__":
    unittest.main()
