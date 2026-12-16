"""Check the same source in an application and the compiler distribution."""
import shutil
from pathlib import Path

import pytest

from bundled_sdk import stage_sdk
from test_diag_agent_format import Compiler


@pytest.fixture
def consumers(kova, tmp_path, monkeypatch):
    binary, std, env = stage_sdk(kova.executable, tmp_path)
    root = std.parent
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("KEEL_FRONTEND_CACHE", "0")
    for directory in (root / "compiler", root / "app"):
        directory.mkdir()
    return Compiler(binary, root / "compiler"), Compiler(binary, root / "app")


def test_source_location_does_not_grant_raw_views(consumers):
    for driver in consumers:
        path = driver.source("input.kova", """package kova_stage1
fn head(xs: []u8) -> u8 { return xs[0] }
""")
        driver.run("check", path)
        path = driver.source("borrow.kova", """package kova_stage1
fn leak(xs: []u8) -> Option[[]u8] { return Some(xs) }
""")
        assert [d["code"] for d in driver.diagnostics(path)] == ["E0712"], driver.directory


def test_pattern_bound_storage_retains_its_manager(consumers):
    # The canonical storage declaration keeps the same identity for both
    # callers. Direct reads alone would not exercise binding a variant.
    storage = Path(__file__).resolve().parents[2] / "compiler/storage"
    shutil.copytree(storage, consumers[0].directory / "storage")
    source = """package kova_stage1
import stage1.storage.vec.{DomainVec}
import std.mem.{ArenaMgr, ByteSize}

fn main() -> i64 {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    let rows = with (mem: scratch) { DomainVec[i64].new() }
    rows.push(42)
    let candidate = Some(rows)
    let Some(xs) = candidate else { return 1 }
    let result = xs.index_get(0)
    scratch.destroy()
    return result
}
"""
    for driver in consumers:
        driver.run("check", driver.source("local.kova", source))
        late = source.replace("return result", "return xs.index_get(0)")
        diagnostics = driver.diagnostics(driver.source("late.kova", late))
        assert {d["code"] for d in diagnostics} == {"E0707"}, (driver.directory, diagnostics)
